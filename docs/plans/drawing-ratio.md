# 绘制比例：三维与二维绘图的轴比例基准

绘制比例功能随 v1.26.0 发布。四图编辑器已随 [v2.2.2](../handoffs/v2.2.2-release.md) 发布到 GitHub 和 MatElab。

## 当前四图编辑器

从「重新分配轴」进入「绘制比例」。打开时暂时收起轴分配窗口并保留草稿，关闭后恢复。编辑器保持在所属主窗口上方，主窗口仍可操作。编辑器始终绑定标题所示的数据源，同一源再次进入会激活原窗口。卸载数据或原地更换数据代次会关闭失效的编辑器。

- 等大四宫格上排为三维体和 XY，下排为 Y–E 和 X–E。点击聚焦，拖动二维图右上角调节对应轴，左下角固定。拖动三维图旋转视角。
- 蓝色双端滑条随切片焦点控制法向区间，XY 对应 E、X–E 对应 Y、Y–E 对应 X。三个区间各自保留，聚焦三维图时沿用上一个方向。两端重合显示单层，分开后取闭区间均值。拖动中段整体平移。
- 四维数据另有紫色扫描轴滑条。打开时继承原始主页的帧或区间，此后独立预览，选多帧时对闭区间求和。三维数据不显示此行。
- 两条滑条获得焦点时保持原样，方向键可平移选区。
- 原始主页的色带、范围、色阶和体渲染不透明度随设置更新。二维按主画布切片规则着色。三维预览用降采样数据和 Qt 光栅合成，细节可能与全分辨率主画布不同。
- 回转箭头只恢复三轴绘制比例。对勾只提交绘制比例，关闭窗口取消。焦点、视角和取样区间均不写回主页。

窗口及控件在 `bandscope/builtin/data/drawing_ratio_{dialog,controls,slice,preview}.py`，数据源绑定、提交与清理在同目录的 `ui_controller.py` 和 `entry.py`。共享 `DualRangeSlider` 在本窗口关闭可编辑浮窗。

### 本次验收

已通过四图交互、双端滑条、显示映射、数据源生命周期及相关集成测试和严格架构守护。实测采用 `.local/data/WSe2_step.npz`。已在隔离内核中核对主窗口更换色带、色阶和不透明度时的预览更新、鼠标拉伸及扫描范围独立性。

另用合成四维数据从 Windows 工作区数据源卡片进入，自动核对了窗口首次显示、重新激活主窗口、重复打开和返回轴分配时的层级与焦点，以及两条滑条聚焦前后的图像和键盘操作。

运行 `python scripts/validation/verify_drawing_ratio.py --screenshots` 可在 `.local/outputs/drawing-ratio/` 生成浅色四维与深色单帧三维预览。已检查 Windows Qt 隐藏窗口截图，尚未进行维护者手动拖动体验和冻结包验收。下一步可用同一脚本的 `--dialog` 选项实窗复核。

## 初版设计与发布记录（v1.26.0）

### 目标

三根轴（X/Y/E）各有一个「世界长度」，默认值由坐标来源与单位推导；用户可在数据卡片
弹出的「重新分配轴」窗口里进入绘制比例设置并手动拉伸。拉伸结果统一驱动三维主视图、
二维切片页、切片定位小图、出版图导出与 Blender 导出。

### 负责范围与接口约定

| 层 | 模块 | 约定 |
| --- | --- | --- |
| core | `drawing_ratio.py`（新增） | 纯 numpy。`DrawingRatio`（相对默认的倍率）、`resolve_default` / `default_lengths`、`world_lengths` / `world_spacing`、`logical_to_world` / `world_to_logical`、`aspect_2d` / `slice_aspect`、`xy_scales_equal`、`legacy_full_spacing`（无比例信息时的历史默认） |
| core | `analyzer_core` | `logical_to_render_bounds` / `render_to_logical_bounds` 新增 `spacing`；`target_size` 只保留给旧复现与旧测试 |
| core | `source_session` | 会话级 `drawing_ratio`（仿 `fourth_axis_drag`） |
| processing | `display_transfer` | `volume_unit_distance(shape, spacing)`、`opacity_reference_distance(full_shape, spacing)` |
| rendering | `render_core` | `VolumeRenderSession.render(spacing=…)`、`render_axes(spacing=…, full_shape=…)`、`render_2d_slice(aspect=…)`（aspect 进渲染签名） |
| rendering | `slice_locator` | `prepare_locator_volume(lengths=…)` |
| app | `source_workspace` | `_active_drawing_ratio` / `_drawing_default` / `_drawing_lengths` / `_drawing_spacing` / `_drawing_aspect` / `_rotation_allowed` / `_sync_rotation_availability` / `on_drawing_ratio_changed` |
| ui | `drawing_ratio_dialog.py`（新增）、`axis_assignment_dialog` | 「绘制比例…」入口按钮；四图联动、橙色对角虚线、±1% 吸附 |
| exporting | `publication_export` / `publication_renderers` / `publication_models` / `blender_scene` / `blender_project` / `blender_project_dialog` | 三维 spacing 与二维 aspect 随快照冻结；Blender 按各轴实际长度的一半居中 |

### 默认规则

按顺序判定，命中即停：

1. `same_unit`：三轴都有物理依据且单位全相同 → 按各自首末跨度比例。
2. `pair_average`：存在恰好一对轴有物理依据且单位相同 → 该对按跨度比例，第三轴取该对两轴长度的平均。
3. `equal`：其余情况 → 三轴绘制长度相等。

「有物理依据」= `coord_sources == "file"` 且有显式单位且首末跨度为正；索引回退轴一律视为
无单位。结果整体缩放使最长轴等于 200 世界单位。

### 用户已定决策

- 无单位 / 三轴单位各不同时：三轴绘制长度相等（立方体）。
- 手动拉伸：每个数据源一份，随会话保存，进复现文件（schema 7）。
- 橙色对角虚线：只在比例正好等于默认时出现，且仅在弹窗内。
- 导出：出版图与 Blender 都跟随。
- 2D 旋转：X 与 Y 单位不同（含一有一无）、或用户把 X / Y 拉成不同倍率时禁用并提示；
  单位相同或都无单位时保持可用（既有行为）。
- 路径切片页与 EDC 瀑布不跟随。
- 弹窗内的切片双端滑条与扫描轴滑条只作预览。

### 验证状态

- 自动化：`tests/core/test_drawing_ratio.py`、`tests/rendering/test_render_2d_aspect.py`、
  `tests/ui/test_drawing_ratio_dialog.py`、`tests/integration/test_drawing_ratio_session.py`
  已通过；受影响模块（core / processing / rendering / exporting）定向回归通过。
- 既有测试同步更新（未删除断言）：参考距离改传 spacing、复现 schema 断言 6 → 7、
  `render_2d_slice` 的 kx–ky 等比断言改为按绘制比例计算、二维 aspect 归入渲染签名。
- 全量回归：`python -m unittest discover -s tests -t . -v` 2981 项通过（2026-12-08）。
- 真实数据脚本：`scripts/validation/verify_drawing_ratio.py` 已对 `.local/data/WSe2_step.npz`
  跑通。**实测结论：该文件提供 kx / ky 坐标数组但没有单位元数据，按规则命中 `equal`（立方体），
  与原计划预期的 `pair_average` 不同**——规则本身按用户决定执行，数据缺少单位元数据时
  只能回退立方体。
- 未执行：绘制比例窗口的人工视觉复核（拉伸手感、留白与色条落位、橙色虚线出现/消失、
  旋转禁用提示）、出版图与 Blender 出图比例的实窗对照、冻结包与安装器验收。

### 已知限制与后续

- 单位元数据只来自文件：轴分配窗口目前只能给扫描轴填单位，X / Y / E 的单位无法手工声明。
  没有单位元数据的数据永远命中 `equal`；若需要让用户手工声明 X / Y / E 单位，另开任务。
- 拉伸会改变体渲染的不透明度单位距离（几何一致），浓淡观感会随之变化，需实窗确认。
- 相机在比例变化后按「保持方向 + 包围球半径比缩放距离」重新取景，是否覆盖用户手动缩放需确认。
- 弹窗四图同时渲染（离屏迷你体渲染 + 三张 matplotlib）的交互帧率未实测。

### 初版后续计划

1. 维护者人工视觉复核（见「未执行」）。
2. 确认是否需要为 X / Y / E 增加手工单位入口。
3. 发布跟进：随下一个版本发布，发布前补冻结包与安装器验收。
