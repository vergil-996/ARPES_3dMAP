# BandScope 1.x 业务功能与交互恢复交接

## 2026-12-18 接续轮（已完成）：导出复测、Blender 快照对齐、主页单层切片、比例与旋转状态流程

本轮已按下方「2026-12-18 接续位置」执行第 1–3 步的离屏部分，主记录见[全面插件化总计划](../plans/full-pluginization.md)第 6 节第 75 条。改动仍全部未提交、未推送。

1. **四段复测全绿**：绘图比例 40、导出 179、持久化 12、严格架构 53（`.local/logs/parity-retest-*.log`）。
2. **Blender 裁剪快照与 1.x 不一致，已修复**（依据 v1.28.0 源码对照，1.x 未实跑）：`bandscope/builtin/export/blender.py` 的适配器改为与出版图共用同一份完整冻结（绝对裁剪边界、完整域形状与坐标、实时 / 页面相机、显示样式、复现配方）；`blender_batch.list_blender_pages` 按 `surface_kind_for(page)` 排除二维切片页；回归断言含桩相机下的实时相机对照。仍与 1.x 有差异：`viewport_aspect` 固定 1.0。本机未安装 Blender，`.blend` 生成与回读未执行。
3. **通用出版导出器**：`tests/integration/test_drawing_ratio_rendering.py` 新增实导断言（裁剪 + 倒序轴 + 非默认倍率，与 `capture_publication_snapshot` 对照）。`core.export.export_page` 对 png / pdf / svg 强制走页型 `export_payload`，该导出器不参与生产出版图导出。
4. **主页单层切片**：`HomePageProvider` 新增 `surface_kind_for(page)`，显式 `slice_axis` / `slice_info` 的主页按二维渲染面出图；单层裁剪 / 普通 3D 裁剪 / 置空保持 3D。回归用例在 `tests/integration/test_parity_flow_2_slices_and_views.py`。**二维裁剪已补齐**：此前对二维主页单层切片页执行 2D 裁剪时回执 `ok` 但裁剪区域被静默丢弃；现 `compute_render_model` 对 `MAP_2D` 结果按裁剪工具同口径重放二维区域（裁剪 / 置空 / 多区域叠加），回归用例 `test_home_slice_page_2d_crop_and_erase_reach_the_rendered_slice`，边缘实测见 `.local/logs/parity-slice-crop-edges.log`。**两处边缘（已实测，未改）**：无 `core.data` 的调用方冻结裁剪页时 `prepare_blender_scene` 显式报错；页面挂载后才写入 `slice_axis` 时画布不重新解析渲染面，视图报 `MAP_2D` 错误（`.local/logs/parity-edges-probe.log`）。
5. **比例与旋转可用性**：新增 `tests/integration/test_drawing_ratio_state_flows.py` 5 项，覆盖切源、原地定标、轴重排、保存重开。
6. **分段回归**：显示控件 239、导出 179、数据 83、画布 232、切片 41、工作区 236、定标 29、持久化 29、比例 48、七条流程 25、严格架构 53、Blender 场景库 49、裁剪 102，全部 0 失败。回归中另发现并修复一处既有工作区回归（上一轮 `surfaces.py` 的 `display_map` 与裁剪测试夹具的预转置模型冲突，已给夹具补 `image_order: "yx"` 标记）。

### 下一位 Agent 的执行顺序（更新）

1. 真实 Blender 安装后做 `.blend` 生成与回读：裁剪页体数据位置、相机、配方旁车。
2. 前台原生窗口对照**已完成**（主记录第 76 条，产物 `.local/outputs/parity/measurements/20261218-full/`）：3D 体积在前台窗口确认可见；当前树在启动、页面切换、右键菜单、EDC 上不慢于 1.x，**加载、不透明度 / 时间轴 / 色阶拖动、色带切换、数据源切换、新建切片慢于 1.x**，其中数据源切换与两处「松手到精确帧」相对改动前快照有回退。
3. 新开优化轮次（待维护者决定优先级）：拖动预览与松手精确帧、数据源切换、加载到首帧、色带切换；验收工具即 `scripts/validation/parity/run_comparison.py`（需独占前台窗口）。
3. 两处与 1.x 的差异待维护者裁定：主页单层切片页是否补切片定位器叠加层；单层 3D 裁剪页是否改回二维切片视图（当前保留三维薄片）。
4. 其余未执行项：真实模型调用、真实更新链路、安装包独立进程安装、人工视觉复核。

## 2026-12-18 接续位置

**接手后先复测最后一笔导出改动，再处理主页单层切片。** 原六阶段已有实施记录，见[全面插件化总计划](../plans/full-pluginization.md)第 6 节第 69–74 条。优先核对下列增量，再接续未完成的实窗、性能和逐插件验收。历史全目录回归结果只适用于当时的代码。

工作区为 `D:\ARPES_3dmap\ARPES_3dMAP`，交接时在 `main`，HEAD 为 `2385bc7`。以 `v1.28.0`（`5c32e19754cf8af52b80e426941afc40919ed519`）为恢复基准。当前大量改动和新文件仍在工作区，未提交、未推送。接手请沿用这个目录，核对 `git status --short`，不要覆盖已有工作。单看 HEAD 或 `git diff` 会漏掉本文、新测试、`drawing_geometry.py`、`publication_state.py` 及此前的未跟踪文件。

### 当前成果和责任文件

- **Agent 对话窗口**按用户要求以旧版形态、布局和交互逐项一致为目标，上一轮已做专项恢复。可在 `.local/outputs/agent-ui-v128-compare/` 对照旧版和现版明暗主题、空会话、消息、卡片等状态。最终专项日志 `.local/logs/agent-v128-checkall.log` 共 219 项通过，`agent-v128-shell-all.log` 共 79 项通过。不要把该结果当作所有系统缩放、实际模型交互和人工验收已经完成。
- **绘图比例**使用原有 [drawing_ratio.py](../../bandscope/core/drawing_ratio.py)，与基准版相同。旧版依据为 `git show v1.28.0:bandscope/app/source_workspace.py` 第 528–641 行、`refactored_app.py` 第 10282 行及 `exporting/publication_export.py` 的 `_freeze_2d`。三轴有可信同单位坐标时按绝对跨度，两轴同单位时第三轴取平均，其余等长。默认最长轴归一到 200，再乘各源 X、Y、E 倍率。
- **2D**由 [drawing_geometry.py](../../bandscope/rendering/drawing_geometry.py) 和 `bandscope/builtin/canvas/{service,surfaces,plot_coordinate_tooltip}.py` 接入。每单位显示比例以完整源坐标计算，归一化画布的图框高宽比再乘可见纵横跨度之比。保留倒序、翻转、裁剪、增强图层、坐标气泡和切片定位器。数据服务的原始单层切片按横纵轴顺序存放，显示时仅转置一次，积分图已是行列顺序。
- **3D**由 `canvas/{service,surfaces,geometry3d}.py` 和 `display_controls/{home_page,render_support}.py` 处理。按完整域采样数计算体素间距，裁剪记录绝对索引。插件仍使用居中的单位立方体，投影、拾取与粒子落位映射到实际 VTK 网格。改变比例时保持视线方向和上方向，焦点取新长度的一半，距离和正交缩放乘新旧对角线之比。不要在刷新前重置相机。
- **入口和导出**由 `bandscope/builtin/data/{entry,ui_controller}.py` 统一处理提交、重置和复现命令的同源视图刷新。出版图冻结比例和有方向的轴范围，Blender 快照按完整域计算间距。最后又将 `bandscope/builtin/export/{entry,exporters}.py` 的通用 2D 出版导出器接入 `publication_state.py`，并为无数据服务的快照保留已冻结的 `drawing_aspect`。**最后这三处导出改动尚未复测。**

### 验证证据及范围

- [新增集成测试](../../tests/integration/test_drawing_ratio_rendering.py) 5 项通过，覆盖三个平面、倍率提交和还原、非方形切片、裁剪、拾取、转置、倒序刻度、气泡、出版快照与正交相机。调整了 [数据模块既有断言](../../tests/builtin/test_data_phase4.py)，旧断言要求重置相机，与正式版保持方向的实现冲突。
- `.local/logs/drawing-ratio-c-*.log` 中画布 232、显示控件 239、切片 41、导出 179、跨插件流程 2 和 5 共 7、严格架构 53 项通过。另见 `drawing-ratio-b-*.log` 中数据 83、流程 4 共 3、体绘制质量 3、独立显示 12 项通过，`drawing-ratio-a-tests.core.test_drawing_ratio.log` 中核心算法 35 项通过。早期 A 轮数据失败已在 B 轮修正并复测。不同轮次有重复，不累计为全量回归。
- **Windows 原生 Qt + VTK 实测**使用 `.local/data/WSe2_step.npz` 第 3 索引帧，形状 150×150×200。该文件未声明三轴单位，基准算法得默认长度 200、200、200。倍率 1.5、0.75、1.25 后，实际网格长度 300、150、250。XY、XE、YE 图框高宽比为 0.5、0.833333、1.666667，与从标签直接加载的算法一致。相机方向、正交缩放和拾取往返通过。
- 原生结果在 `.local/outputs/drawing-ratio-v128/windows.json`、`wse2-3d.png`、`wse2-XY.png`、`wse2-XE.png`、`wse2-YE.png`，日志为 `.local/logs/drawing-ratio-windows.log`。本轮用隐藏窗口读 VTK 和 Matplotlib 渲染结果，未测前台窗口可见时延、遮挡、鼠标手感及完整界面像素一致性。原生探针为临时执行，未保存成仓库脚本。上述本地证据不提交。

### 下一位 Agent 的执行顺序

1. 先按下方命令复测导出、绘图比例、持久化和严格架构。补一条从通用 `PublicationExporter` 实际导出 2D 图的断言，与 `capture_publication_snapshot` 对照裁剪范围、倒序轴和非默认倍率。确认 Blender 裁剪快照的紧凑索引及相机中心与旧版一致，尚未运行 Blender 本体。
2. **待复现的主页单层切片问题。** `HomePageProvider.surface_kind` 仍固定为 `3d`，但 `data.capture_view_data` 在提供 `slice_axis + slice_index` 或 `slice_info` 时会给出 `MAP_2D`。现有三平面集成测试使用 `builtin:axis_integral`，不覆盖此入口。用真实内核创建 `builtin:home` 的 X、Y、E 单层页，检查附着的渲染面和实际出图。若复现，沿用公开的 `surface_kind_for(page)`，检查 `_home_slice_axis`、`compute_render_model`、`slice_locator_scene` 的维度一致性。分开验证单层裁剪、普通 3D 裁剪与擦除，保留原始取数语义和正确工具栏。此处仅查阅源码，未改分派逻辑。
3. 补做不同源之间切换、重新定标、轴重排、保存并重开复现文件后的比例和旋转可用性检查。对照旧版验证前台原生窗口下的拖动、缩放与切片定位，按原计划补齐第 6 阶段尚未完成的对照。用户强调 Agent 窗口要一模一样，性能以 1.x 为下限，所有控件都需验证。

在仓库根目录用 PowerShell 分段运行。正式验收将各段完整日志单独写入 `.local/logs/`。

```powershell
$env:QT_QPA_PLATFORM = 'offscreen'
$env:QT_SCALE_FACTOR = '1'
$env:BANDSCOPE_INVARIANTS_STRICT = '1'
$python = '.\.venv\Scripts\python.exe'
& $python -B -X faulthandler -m unittest -v tests.integration.test_drawing_ratio_rendering tests.core.test_drawing_ratio
& $python -B -X faulthandler -m unittest discover -s tests/builtin -t . -p 'test_export*.py' -v
& $python -B -X faulthandler -m unittest -v tests.builtin.test_persistence_phase5 tests.integration.test_parity_flow_5_publication_and_recipe
& $python -B -X faulthandler -m unittest -v tests.architecture.test_pluginization_invariants
```

改到主页或画布后，分别用上面的 `discover` 命令替换匹配模式为 `test_canvas*.py`、`test_display_controls*.py`、`test_slicing*.py`、`test_data*.py`，再跑 `tests.integration.test_parity_flow_2_slices_and_views`。真实窗口另开进程设置 `QT_QPA_PLATFORM=windows`，严禁在 offscreen 下嵌入 Win32 QVTK。

## 原任务和授权

你是本任务的主 Agent，负责实现、集成、验收和交付。**我已授权你直接实施完整计划，按第 1 至第 6 阶段的顺序连续执行，直到全部完成。你可以自主决定子 Agent 的数量、职责、分派和调整方式。** 同一阶段内可以并行，完成一阶段后直接继续下一阶段，无需等我逐段确认。

## 接手与分工

1. 在 `D:\ARPES_3dmap\ARPES_3dMAP` 读取根目录及目标路径适用的 `AGENTS.md`，先运行 `git status --short`、`git log -1 --oneline` 和 `git diff --stat`。检查暂存区和未跟踪文件。工作区已有其他任务的窗口、渲染和 Agent 等改动，三份计划也可能尚未提交。以实际文件为准，保留他人成果。
2. 完整阅读 [六阶段总计划](../plans/full-pluginization-parity.md)、[19 个插件清单](../plans/full-pluginization-parity-plugins.md) 和 [七条跨插件验收流程](../plans/full-pluginization-parity-validation.md)。按仓库约定查阅模块地图、插件开发和测试说明。先核对[全面插件化总计划](../plans/full-pluginization.md)第 6 节的最新记录。本次按恢复计划的六个阶段推进，原架构改造的 Wave 编号另计。
3. 简要说明范围、责任目录、共享文件、验证命令和交付物后开始工作。每个子任务明确输入、输出、可改文件、验收条件和证据位置。主 Agent 统一协调外壳、公共契约、生命周期、刷新时序及其他共享文件，避免多人同时编辑同一文件。你负责审查合并结果并复验跨插件行为。
4. 每阶段完成后，在上述主记录中更新已完成项、验证证据、未解决项和下一步。中断后从首个未完成项继续。发现失败先定位、修复和复测。遇到外部依赖或权限阻塞，保留未通过状态，完成不依赖该阻塞的工作，条件恢复后按顺序补验。只有确实需要我做决策或授权时再询问。

## 已确定的目标

- 以最后一个 1.x 正式版 **`v1.28.0`（`5c32e19`）** 为准。保留 2.0 插件化架构和有价值的新增能力，恢复旧版控件形态、层级、操作逻辑、状态和科学结果。单列有意保留的差异及理由。`8302f03` 用于追溯并行会话等后续增量。
- 覆盖 15 个随附插件和 4 个官方外部插件。用户列举的问题只是起点。旧版已消失的功能、现版多出的误用入口、隐藏条件、失败和取消路径都要检查。
- 所有控件都纳入性能验收。每类控件在各场景下至少 95% 的输入须于 50 毫秒内产生可见反馈。加载至首帧可操作、画布预览和松手后的精确刷新均不得慢于同机同条件的 v1.28.0。继续改善旧版本身的卡顿，保证科学精度和导出正确性。

## 依次执行六个阶段

1. **建立对照。** 在独立环境运行正式版与现版。由旧版源码、测试和实窗操作反查全部业务入口，再从现版插件反向核对。建立差异清单，逐项记录触发条件、旧版依据、当前表现、责任插件、处理决定和复验结果。保留改动前的截图、数值和时延。
2. **修复公共性能问题。** 从不透明度曲线拖动追到页面写入、事件分发、整窗刷新、计算和绘图，实测重复开销。单独跟踪文件读取、建页和首帧。覆盖普通输入、拖动、时间轴、切源及多视图。恢复连续预览和最终精确提交，防止过期结果覆盖新状态。
3. **恢复操作入口。** 按视图、页面、工具模式和右键命中对象恢复菜单与浮动工具栏。XY、XZ、YZ 仅在 3D 显示。恢复返回来源、重置视角、放大、翻转、显示坐标和信息卡定标。将 EDC、切片内强度积分和新增框选范围放回框选次栏。验证错误入口也已消失。
4. **恢复分析流程。** 依次处理定标与去噪、框选与裁剪、切片与局部增强、能谱分析。重点验证原位定标保留页面、3D 二阶导方向选择、多框并集、扫描轴限制、物理坐标及派生页冻结。遇到现版测试固化退化行为，依据旧版证据补齐正反例并修正，保留原有有效保护。
5. **恢复输出和扩展。** 顶栏导出出版图，悬浮栏按页导出数据。实测各种适用格式、相机快照、复现文件成对保存及重开。恢复 Agent 旧窗口与搜索，保留并行会话、目标绑定、授权和中断恢复。验证更新设置及四个外部插件的独立、组合和启停行为。
6. **整体验收。** 逐一复查 19 个插件和七条跨插件流程。按[开发与测试](../development/testing.md)执行受影响测试、`BANDSCOPE_INVARIANTS_STRICT=1` 架构检查和分目录回归。自动化只用隔离环境和合成数据。另用 Windows 原生窗口与 `.local/data/WSe2_step.npz` 做真实数据、交互和性能对照。对未达标项继续修复并复测受影响流程。

## 交付要求

提交给我六阶段完成情况、全量差异及处理清单、改动文件、验证命令与结果、前后性能数据、代表性截图和证据路径。按插件和场景报告样本数、50 毫秒达标比例、中位数、第 95 百分位耗时、最长停顿及漏反馈。信号触发或静态截图不能证明可见时延。将未执行、环境阻塞和人工待验收项分别写清，存在缺口时不得宣称全量通过。

本次任务范围是恢复、优化和验收。沿用仓库的证据存放和权限约定，不擅自推送、打标签或发布。按本文开头的接续位置继续，保留已完成的阶段成果，补齐未验收项。
