# 裁剪工具与框选工具解耦重构及多次裁剪聚焦修复

- 日期：2026-12-10
- 状态：实施完成并已验收（2026-12-11），已随 v1.26.1 发布 GitHub 与 MatElab（2026-12-11）。源码、自动化测试与 16 个实窗验收脚本均已改到新契约；自动化回归与 WSe₂ 实窗验收结果见文末「验收记录」，已知限制与未执行项同处列出。
- 本文是该事项唯一状态主记录。

## 目标

1. 修复 3D 视图多次裁剪 / 裁空后焦点误跳到已有裁剪结果页的问题，并消除切视图期间裁剪模式向新建结果页泄露的时序缺陷。
2. 彻底解耦「裁剪工具」与「框选工具」：拆分原被裁剪、裁空、框选三者共用的 `CropController` 与 `CropPopup`，建立独立控制器、数据模型与交互浮窗。
3. 将原「裁剪」「裁空」合并为单一「裁剪」工具：画布工具条移除独立裁空按钮；裁剪工具最多生成 1 个无编号交互盒框，在浮窗内选择「裁剪」或「置空」，不再出现「移除选区」按钮。
4. 建立严格工具互斥：裁剪工具与框选工具不能同时置黑；点击任一工具时，另一工具主动置灰、收起浮窗并隐藏其交互盒框。
5. 重构框选工具交互与编号系统：
   - 框选盒框改为**左键轻点**呼出对应交互框（与左键拖拽缩放 / 移动 / 旋转视角严格区分），取消右键呼出；
   - 每个结果页（3D / 2D）拥有独立编号池（从 `1` 开始分配 `Z1, Z2, ...`），删除某盒框后空出的最小正整数编号由下一次新建复填；
   - 框选交互框内提供「区域名称」读写框（`QLineEdit`），实时更新 3D（支持中文 / 希腊字母字体）与 2D 盒框标签及弹窗标题；
   - 「移除选区」归属框选交互框独有，且框选交互框不再出现「裁剪 / 置空」按钮。

## 根因调查结论（多次裁剪 / 裁空聚焦到已有裁剪结果页）

排查了全仓库全部 `activate_view` / `activate_page` / `view_clicked` 调用点，并在 Windows（`QT_SCALE_FACTOR=1.25`）真实 VTK 窗口上实测连续 4 次 3D 裁剪：

1. **主因：`CropPopup` 越界压在相邻已有裁剪页上 + `ViewGrid` 拦截顶层 `QWindow` 点击**
   - `bandscope/ui/crop_controls.py` 中 `CropPopup.show_near()` 以当前视图右侧悬浮工具条按钮为中心弹出 360px 宽的 `Qt.Tool` 浮窗，且 `_user_position` 跨视图全局共享。出现 2 个及以上视图后，浮窗及底部「裁剪 / 裁空」按钮会直接覆盖在相邻或下方已存在的裁剪结果视图上（实测第 4 次裁剪时 `apply_button` 中心正压在已有裁剪页 `裁剪 - 裁剪 - syn` 上）。
   - 已发布的 v1.26.0 中，`bandscope/ui/view_grid.py` 对非 `QWidget`（即 `CropPopup` 的原生 `QWidgetWindow`）判定为非浮窗事件，直接触发 `view_clicked` 切焦到下方已有裁剪结果页（裁空共用同一浮窗，必现同一问题）。
   - 即使补充了 `_covered_by_other_window()`，`_is_view_event(watched)` 对独立顶层 `QWindow` 仍返回 `True`，双击穿透（第一击隐藏浮窗、第二击落到下方视图）或透明圆角边缘命中时依然脆弱。
2. **伴生缺陷：切视图状态时序泄露**
   - `ResultWorkspace.activate_view(new_view)` 先触发 `activate_page -> on_result_page_activated -> global_refresh`，此时窗口级单例 `crop_controller.enabled` 仍残留旧视图的 `True`，直到随后的 `view_activated -> _on_view_focused` 才切回新视图状态；导致新建结果页在首帧渲染期间被 `_activate_crop_context` 顺手分配草稿盒并递增全局编号。
3. **机制边界：视图数量上限 `MAX_VIEWS = 6`**
   - 已打开 6 个视图时继续裁剪会触发 `view_open_rejected` 提示并仅登记到左侧页面树，焦点保持在原视图（若从既有裁剪页发起则仍停在该页）。

## 已确认的 4 项细节（2026-12-11）

维护者确认按推荐方案落定：

1. **合并裁剪浮窗的操作入口**：底部并排 **`[ 裁剪 ]`**（主按钮）与 **`[ 置空 ]`**（次按钮），一键直接执行。
2. **执行裁剪 / 置空后源视图状态**：执行成功后自动退出源视图的裁剪模式（按钮置灰、隐藏盒框与浮窗）。
3. **2D 切片页同步改造**：2D 切片页与 3D 视图同步采用同一套解耦契约（单盒无编号裁剪 + 独立编号可改名左键呼出框选）。
4. **框选改名与 EDC 联动**：框选区域改名后，多选区 EDC 曲线名优先采用自定义名称；未改名沿用既有 `EDC #1` / 坐标规则。

## 负责范围与接口约定

| 范围 | 归属 | 说明 |
|---|---|---|
| 多视图点击拦截加固 | `bandscope/ui/view_grid.py` | `_is_view_event` 仅放行主窗口自身窗口树内的 `QWindow`，独立顶层 `Qt.Tool` / `Qt.Popup` `QWindow` 一律不拦截；保留 `_covered_by_other_window` |
| 每视图交互态整理 | `bandscope/app/view_surfaces.py`、`bandscope/app/view_surfaces_host.py` | `ViewInteraction` 用 `active_box_mode`（`none` / `crop` / `box_select`）替代 `crop_enabled` / `crop_operation`，拆分裁剪与框选浮窗显隐/位置及左键轻点状态；`OVERLAY_BUTTON_ATTRS` 移除 `btn_tb_erase` |
| 通用浮窗基类与独立裁剪工具 | `bandscope/ui/crop_controls.py` | 抽离纯 UI 基类 `FloatingBoundsPopup`（`show_near` 优先约束在活动视图内、工具条左侧，按视图记忆位置）；`CropPopup` 固定标题「裁剪范围」，底部为「裁剪」「置空」，移除「移除选区」；`CropController` 每页最多 1 个无编号草稿，`apply_requested(str)` 发出 `"crop"` / `"erase"` |
| 独立框选工具 | `bandscope/ui/selection_box_controls.py`（新增） | `SelectionBoxEntry`、`SelectionBoxPopup`（含「区域名称」读写框、坐标输入与独有的「移除选区」按钮，无裁剪/置空按钮）、`SelectionBoxController`（每页独立编号池、最小空闲正整数回收、改名与增删接口） |
| 画布悬浮工具条 | `bandscope/ui/canvas_overlay.py` | 移除独立 `erase_button`，保留 `selection_button` 与合并后的 `crop_button`；`_layout_obstacles` 同时避让 `crop_popup` 与 `selection_box_popup` |
| 工具互斥、事件过滤与 2D 选框 | `bandscope/app/crop_integration.py`、`bandscope/ui/interactive_crop_box.py` | 新增单一模式切换入口 `_set_canvas_box_mode(mode)` 与 `_deactivate_canvas_box_tools()`；框选左键轻点命中（手柄 / 边缘 / 盒内）且位移不超过拖动阈值时呼出 `SelectionBoxPopup`，取消右键呼出；2D 裁剪无标号、框选带自定义或 `Z{id}` 标号 |
| 3D 盒框渲染、CJK 标号、射线命中与主窗口接线 | `bandscope/app/refactored_app.py` | 同时持有 `crop_controller` 与 `selection_controller`；失焦立即复位控制器避免跨页泄露；3D 裁剪无标号，3D 框选标号配置 CJK/Unicode TrueType 字体（如 `msyh.ttc` / `simhei.ttf`，缺失时回退默认字体）并在改名时即时重绘；3D 左键命中按「手柄 → 12 条棱边 → 盒体射线 AABB」三级判定 |
| 下游消费方与工具互斥 | `bandscope/app/edc_integration.py`、`bandscope/app/enhancement_integration.py`、`bandscope/app/path_slice_integration.py`、`bandscope/app/source_workspace.py` | EDC 与切片内强度积分改读 `selection_controller`；局部增强、折线路径改调 `_deactivate_canvas_box_tools()`；换源与删页同时清理两个控制器 |
| 自动化测试 | `tests/ui/`、`tests/integration/` | 均使用合成数据，覆盖 `view_grid`、`canvas_overlay`、`crop_controls`、`erase_regions`、`multi_region_interaction`、`edc_integration`、`selection_slice_dos`、`view_isolation` 等 |

共享文件说明：本任务涉及主窗口 `bandscope/app/refactored_app.py`、`bandscope/ui/view_grid.py` 及 `bandscope/app/view_surfaces_host.py`，实施前先检查工作区未提交改动，不覆盖其他任务成果。

### 关键架构补充与后续关注点

- **窗口级单例与多视图状态同步**：本轮先完成裁剪 / 框选解耦并修正失焦复位时序；后续可进一步把工具控制器彻底下沉到每视图 / 每页持有，减少 `refactored_app.py` 中 40+ 个动态属性代理的脆弱面。
- **局部增强编号**：`bandscope/app/enhancement_integration.py` 中 `R1/R2` 的 `next_label` 同样删后不回收（但已按页独立），本轮不越界修改，可留作后续清理项。

## 实施落点（2026-12-11）

| 范围 | 文件 | 落点 |
|---|---|---|
| 通用浮窗基类与裁剪工具 | `bandscope/ui/crop_controls.py` | `FloatingBoundsPopup`（标题行、六个数值输入、错误提示、拖动、让位、按视图键记忆位置、`show_near` 夹进活动视图）；`CropPopup` 标题固定「裁剪范围」、底部并排 `crop_button`「裁剪」/ `erase_button`「置空」、`apply_requested(str)`；`CropController` 每页一个无编号草稿，`activate()` 只恢复、`ensure_draft()` 工具开启时补、`deactivate()` 失焦复位 |
| 独立框选工具 | `bandscope/ui/selection_box_controls.py`（新增） | `SelectionBoxEntry`（编号 / 自定义名称 / 几何）、`SelectionBoxPopup`（区域名称框 + 坐标 + 独有的「移除选区」）、`SelectionBoxController`（每页独立编号池、最小空闲正整数复填、改名、增删） |
| 每视图交互态 | `bandscope/app/view_surfaces.py`、`view_surfaces_host.py` | `ViewInteraction` 用 `active_box_mode` 取代 `crop_enabled` / `crop_operation`，两个浮窗各自的显隐与位置、左键轻点待定状态；`OVERLAY_BUTTON_ATTRS` 移除 `btn_tb_erase` |
| 工具互斥与事件 | `bandscope/app/crop_integration.py`、`bandscope/ui/interactive_crop_box.py` | `_set_canvas_box_mode(mode)` / `_deactivate_canvas_box_tools()` 单一入口；左键轻点（位移 ≤ 4 px）呼出；右键只弹轴标题菜单；2D 选框 `on_click`；裁剪草稿键 `CROP_BOX_KEY = 0` |
| 主窗口接线 | `bandscope/app/refactored_app.py` | 双控制器；失焦立即 `deactivate()`、聚焦按视图恢复；3D 裁剪无标号、框选标号走系统 CJK 字体；左键三级命中（手柄 → 12 条棱边 → 盒体射线）；`on_cut(operation)` 成功后自动退出裁剪模式 |
| 画布工具条 | `bandscope/ui/canvas_overlay.py` | 移除独立裁空按钮；次级栏与旋钮浮层同时避让 `crop_popup` 与 `selection_box_popup` |
| 多视图点击拦截 | `bandscope/ui/view_grid.py` | `_is_view_event` 只放行网格自己的控件与主窗口自身窗口树内的原生 `QWindow`（`_owns_native_window`），保留 `_covered_by_other_window` |
| 下游消费方 | `edc_integration.py`、`source_workspace.py`、`view_recipe_integration.py`、`enhancement_integration.py`、`path_slice_integration.py` | EDC 与切片内强度积分读 `selection_controller`；EDC 曲线名优先用自定义名称；局部增强 / 折线路径 / 换源 / 删页 / 复现恢复统一清理两个控制器 |

实施中的两处取舍（超出计划原文）：

- 置空结果页标题前缀由「裁空」改为「置空」，与浮窗按钮文案一致；`crop_regions` 里的 `operation: "erase"` 数据契约不变。
- 3D 盒框重叠时（默认第一个是整幅、后续内缩嵌套），同一级命中里距离相差不超过 2 像素视为重合，取体积最小的盒框；否则内层盒面永远点不中。左键轻点定下的活动盒框在松手后的 VTK 回调里保持权威，回调只同步几何。

## 验收标准

### 自动化回归

```powershell
.\.venv\Scripts\python.exe -m unittest tests.ui.test_view_grid tests.ui.test_canvas_overlay tests.ui.test_interactive_crop_box tests.integration.test_crop_controls tests.integration.test_crop_integration tests.integration.test_erase_regions tests.integration.test_multi_region_interaction tests.integration.test_edc_integration tests.integration.test_selection_slice_dos tests.integration.test_view_isolation tests.integration.test_rotated_crop tests.integration.test_rotated_edc -v
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
.\.venv\Scripts\python.exe -m compileall -q bandscope plugins scripts tests start.py
```

### 真实窗口与视觉验收（`.local/data/WSe2_step.npz`，`QT_QPA_PLATFORM=windows`）

1. 连续 4 次以上 3D 裁剪与置空（含从主页及已有裁剪页反复发起），每次均正确聚焦到新建结果页，浮窗默认落在活动视图内部，点击浮窗不会误跳到下方已有裁剪结果页。
2. 工具条不再出现独立裁空按钮；点击「裁剪」生成唯一无编号盒框与带「裁剪 / 置空」的浮窗（无「移除选区」）；再点击「框选范围」时裁剪按钮主动置灰并隐藏裁剪盒框与浮窗；反向点击同理，两个工具永不同时置黑。
3. 框选模式下新增 `Z1, Z2, Z3` → 删除 `Z2` → 新增确认复用 `Z2`；切换到另一个 3D 结果页开启框选，确认独立从 `Z1` 起编号。
4. 3D / 2D 框选盒框左键轻点（手柄、边框、盒面）呼出对应交互框，左键拖动盒框或旋转视角不误弹，右键不再呼出框选交互框；交互框仅含名称读写框、坐标输入与「移除选区」。
5. 在名称读写框输入中文与符号（如 `Γ点`、`区域A`），3D 与 2D 画布标签实时更新且无乱码，清空恢复 `Z{id}`；点击「移除选区」仅删除该盒框。

## 验收记录（2026-12-11）

### 自动化回归

- 计划定向回归命令：307 项 OK（定稿后复跑）。
- 分目录全量回归（`python -m unittest discover -s tests/<目录> -t . -v`）：10 个目录共 3372 项全部 OK（`tests/integration` 923 项约 304 s）。
- 新增 `tests/ui/test_selection_box_controls.py`：22 项 OK。
- `python -m compileall -q bandscope plugins scripts tests start.py`：通过。

### 真实窗口验收（`.local/data/WSe2_step.npz`，`QT_QPA_PLATFORM=windows`，本机 `QT_SCALE_FACTOR=1.25` / DPR 1.5625）

| 计划验收项 | 结果 | 依据 |
|---|---|---|
| 1. 连续 4 次以上裁剪 / 置空（含从已有裁剪页发起）每次聚焦新建结果页；浮窗落在活动视图内；点击浮窗不误跳 | 通过（6 视图布局下浮窗放不进格子高度，见已知限制） | 集成自检：4 次裁剪 + 1 次置空，每次新建 1 个视图且活动视图即新视图，浮窗空白处点击不切焦；`verify_volume_multiview_swarm.py` 55 项通过 |
| 2. 工具条无独立裁空按钮；裁剪生成唯一无编号盒框与「裁剪 / 置空」浮窗（无「移除选区」）；两工具互斥 | 通过 | `verify_crop_window.py` 52 项全部通过 |
| 3. 编号池 Z1/Z2/Z3 → 删 Z2 → 新建复填 Z2；另一页独立从 Z1 起 | 通过 | `verify_crop_window.py`、`verify_multi_region_edc.py` |
| 4. 左键轻点（手柄 / 边框 / 盒面）呼出，拖动不误弹，右键不呼出；交互框只有名称框、坐标与「移除选区」 | 通过 | `verify_crop_window.py`、`verify_interactive_crop_box.py` 32 项、`verify_multi_region_edc.py`、集成自检（3D 手柄 / 盒面 / 棱边） |
| 5. 中文 / 希腊字母改名实时更新 3D 与 2D 标号与弹窗标题，清空恢复 Z{id}；「移除选区」只删该盒框 | 通过 | `verify_crop_window.py`（「区域A」「Γ点」）、`verify_multi_region_edc.py`（「区域A」） |

其它实窗脚本：

| 脚本 | 结果 |
|---|---|
| `verify_interactive_crop_box.py` | 32 项通过 |
| `verify_crop_box_bounds.py` | 6 项通过 |
| `verify_canvas_rotation_dial.py` | 40 项通过、0 失败 |
| `verify_volume_multiview_swarm.py` | 55 项通过 |
| `verify_e_axis_consistency.py` | 17 项通过 |
| `verify_page_shortcuts.py` | 11 项通过 |
| `verify_multi_region_edc.py` | 57/58：3D 多盒 EDC 比较页被 6 视图上限挡住（带视图数量日志重跑：建页时视图 6→6、`add_result_page` 返回 None） |
| `verify_rotated_crop_analysis.py` | 23/25：XZ 切片页被 6 视图上限挡住 |
| `verify_integration_context_menu.py` | 27/33：second_derivative 与 plugin_derived 结果页未成为当前页（带视图数量日志重跑：`二阶导 [X轴积分]` 建页时视图 6→6、`add_result_page` 返回 None） |
| `verify_volume_transition.py` | 4 项通过、7 项失败：连续裁剪被 6 视图上限挡住 |
| `verify_canvas_axis_slices.py` | 22 项通过、5 项失败（旋转数值容差，2026-12-09 已记录的既有缺口） |
| `verify_page_tree.py` | 4 项通过、4 项失败（脚本按字面量 `home` 找主页项，与现有主页 id 不符） |

### 已知限制与未执行项

- **6 视图上限**：`MAX_VIEWS = 6`。`verify_rotated_crop_analysis.py`、`verify_integration_context_menu.py`、`verify_volume_transition.py` 与 `verify_multi_region_edc.py` 的 3D 段连续建结果页时，会被应用拒绝开新视图（页面仍登记到左侧树，焦点不动）。四个脚本的失败都已直接确认（应用提示或视图数量日志）；各脚本的建页数量与本次改动前一致，不是解耦引入的，但我没有在改动前的代码上复跑对照。要让这些脚本跑完，需要在建页前关掉一个非活动视图（`left_workspace.close_view(view_id)`）。
- **小视图里的浮窗**：6 视图（3×2、1500×900 窗口）下每个格子约 450×330，裁剪 / 框选浮窗（360 宽、约 400 高）放不进格子高度，会贴格子左上并向下溢出；水平方向仍在格子内。点击浮窗不会切焦。
- **EDC 自定义名称**：由 `tests/integration/test_edc_integration.py` 的合成用例覆盖；实窗脚本仍用默认 Z 标号生成 EDC，没有新增实窗步骤。
- 未执行：人工视觉复核（标号可读性、浮窗观感、鼠标手感）、150% DPI、冻结包验收、发布流程。自动截图只代表自动操作与数值断言。

## 下一步

1. 维护者人工视觉复核（标号可读性、浮窗观感、鼠标手感）、150% 分数 DPI 独立实跑与冻结包验收。
2. 被 6 视图上限挡住的四个验收脚本可单独修：建页前关掉一个非活动视图。
3. 发布：已随 v1.26.1 发布 GitHub 与 MatElab（2026-12-11）；CI run 48708429483 全绿，发布链路与产物校验见 [v1.26.1 发布说明](../archive/releases/v1.26.1.md)。
