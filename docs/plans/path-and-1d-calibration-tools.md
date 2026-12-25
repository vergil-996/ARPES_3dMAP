# 路径切片结果页与 1D 曲线结果页的定标、裁剪与框选

2026-12-25 · 本文是状态主记录。1D 能量定标使用三条竖线，横轴裁剪使用两条竖虚线。横轴裁剪已随 [v2.2.2](../handoffs/v2.2.2-release.md) 发布。路径页与缩放验收的未完成项见下文。

## 目标

为路径切片和 1D 曲线提供定标与裁剪工具，开放路径切片结果页的框选功能。

1. 路径切片结果页（`builtin:path_slice`）：定标工具可用，只定纵轴能量并写回来源数据体，横轴路径 k 禁用并提示原因；裁剪与框选解除禁用，裁剪和置空都可用，置空区域真正显示为空白。
2. 横轴为 E 的 1D 曲线结果页沿用能量定标的三线交互，两条蓝色竖实线定间距，一条橙色竖虚线定零点。
3. 自定义多曲线页（曲线比较、对数曲线、通用曲线组）：通过新增的通用工具通道接入同一套定标工具。
4. 1D 曲线页通过两条竖线或数值输入选择 X 区间，在子页重绘裁剪结果。所有曲线共用区间，保留当前去噪效果和原页的时间调整能力。

关键设计：定标按采样序号换算；只有页面横轴与本页来源当前 E 轴是同一批采样时才写回来源（并同步冻结副本），否则只改本页并提示。路径页的裁剪区与框选以页面采样序号为锚，来源定标后仍指向原采样区域。

## 用户已确认的决定

| 事项 | 决定 |
|---|---|
| 路径页定标作用域 | 只定能量纵轴，写回来源数据体；横轴 k 禁用并提示 |
| 路径页置空 | 裁剪与置空都可用；修正分段渲染让置空区域显示为空白 |
| 1D 页范围 | 单曲线页与多曲线页都接入 |
| 1D 裁剪 | 仅按 X 闭区间选取各曲线已有采样点，无矩形框或 Y 限制。全部曲线均无有效数据时给出提示，保留原页 |
| 冻结页落点 | 页面横轴与本页来源当前 E 轴是同一批采样才写回来源并同步本页；否则只改本页并提示 |
| 比较页 | 竖线按基准曲线的横轴定位，同一批采样才写回根数据源，独立横轴的其他曲线不动 |
| 多曲线页接入方式 | 给自定义页控制器补通用工具通道（批准改冻结契约的可选钩子说明） |
| 路径页裁剪结果 | 沿用现有行为：新建并聚焦子页 |
| 路径页框选下游 | 仅本页框选；EDC、切片内强度积分在路径页仍不可用 |

## 非目标

- 不改路径页横轴 k 的定标；不改 1D 曲线的纵轴。
- 不把路径页框选接入 EDC、切片内强度积分、局部增强。
- 不发布、不改版本号、不打包、不提交、不推送。
- 除已批准的 `PageViewController` 可选钩子说明外，不改 `bandscope/contracts/*`；实施中若发现必须再改契约，停下报告。

## 实施范围

### 方案四 · 自定义页通用工具通道（契约改动）

- `bandscope/contracts/canvas.py` 的 `PageViewController` 可选钩子说明补充：叠加层设置与清空、视口与数据坐标互转、指针事件转发。既有签名不变；`ICanvasService` 不新增方法。这是本次唯一获批的冻结契约改动。
- `bandscope/builtin/canvas/service.py`：挂载自定义页时按 `hasattr` 探测控制器钩子；存在则叠加层图元转发绘制、指针事件转 `PointerEvent2D` 路由给当前工具并把 `EventAction` 回给控制器、手柄命中由服务统一判定并回填 `hit_handle_id` / `hit_overlay_id`；Esc 两级退出、工具互斥、视图关闭与插件停用时摘除叠加层沿用现有路径。未实现钩子的控制器行为不变。
- `CurvesViewController`（`bandscope/builtin/spectral_analysis/providers.py`）实现上述钩子。

### 方案二 · 路径切片结果页裁剪与框选

- 解除 `entry.py::_croppable_page` 与 `manager.py::_page_can_crop` 对路径页的排除（仍要求有数据源）。
- `compute_path_model` 补齐整页网格 `path_k_full` / `path_e_full`；`model.py` 新增 `build_path_crop_context(snapshot)`（X = 路径 k、E = 本页能量网格、Y 单点、`rotation_angle=0.0`、不使用来源完整轴）。
- 裁剪草稿与框选条目以整页网格 `logical_bounds` 序号为锚；子页重放角度固定 `rotation_angle=0.0`，越界夹持并记日志；框选物理边界在上下文重建时由序号重新推导。
- `manager.remap_page_geometry` 与 `page_geometry.remap_geometry_params` 对路径页跳过来源坐标换算。
- 置空显示修正：分段强度取自页级 2D 裁剪区重放后的数据，使置空处 NaN 进入分段 RGBA。

### 方案一 · 路径切片结果页定标（仅能量轴）

- 槽位 `page_kinds` 增加 `builtin:path_slice`；新增 `is_path_slice_snapshot` 与 `build_path_slice_context`（`plane="path"`、`h_role="K"`、`v_role="E"`、`h_enabled=False` 并给出原因、`rotation_deg=0`、`rotation_applied=False`）。
- 提交经 `snapshot_lib.slice_spacing_single_axis` / `slice_zero_single_axis` 与 `runtime.apply_axes_in_place` 写回来源。
- 必做修正：`page_geometry.remap_geometry_params` 同时换算 `params["source_3d"]["crop_regions"]` 与 `params["path_source"]["crop_regions"]` 里的 3D 裁剪区；路径页顶层 2D 裁剪区横轴不按来源 X 换算。

### 方案三 · 横轴为 E 的 1D 曲线页三线定标

- 单曲线页 `builtin:edc_curve` / `builtin:energy_dos` / `builtin:generic_curve` 与多曲线页 `builtin:curve_comparison_1d` / `builtin:log_curve` / `builtin:generic_curves` 接入；插件曲线页已归入 `builtin:generic_curve` / `builtin:generic_curves`。
- 槽位 `when` 的 `view_kinds=("2d", "1d", "custom")`，对 1D 与自定义页型去掉 `has_source=True`；`enabled_when` 按页面参数判断横轴是否为 E；控制器激活时再校验一次。
- 复用能量定标的 `three_line` 模式。`cal:l1`、`cal:l2` 控制两条间距线，`cal:zero_line` 控制零点线。竖线贯穿绘图区，线身与中点手柄均可左右拖动。浮框隐藏切轴开关，图外零点保留可拖动箭头。
- 进入时在基准曲线的可见采样区间内放置两条间距线。若与零点过近，整体平移两条间距线，零点保持不动。`builtin.canvas.state.viewport_snapshot` 为自定义曲线页补充当前视限。缩放或平移时只更新叠加层，保留采样序号与未确认的输入。
- 同一批采样判定：页面横轴（E 翻转页先按 `(min+max) - x` 还原镜像）与本页来源当前 E 轴存在连续子区间逐点一致。
- 落点：可重算页只提交来源；冻结副本且同一批采样先写本页再提交来源（来源失败回写旧值，本页失败则不提交来源）；非同一批采样或无来源只改本页并提示。比较页 `shared` 整页横轴一起更新，`per_curve` 只作用基准曲线。
- `builtin.spectral_analysis` 注册服务 `builtin.spectral_analysis.curve_pages`（版本 "1.0"）：`read_curve_axes(page_id)` 与 `write_curve_x(page_id, curves, x_unit)`。

## 实施顺序与分工

1. 方案四（画布工具通道）与方案二（路径页裁剪与框选 + 参数换算修正）文件不相交，并行实施。
2. 两者落地后实施方案一与方案三（共用 `bandscope/builtin/calibration/*`，由同一负责人串行完成）。
3. 集成：按目录分段全量回归、严格模式架构守护、编译检查、真实窗口验收、文档收尾。

## 当前状态

| 方案 | 状态 | 负责范围 |
|---|---|---|
| 方案四 | 已实施，独立评审后修正完毕 | `contracts/canvas.py`（仅钩子说明）、`builtin/canvas/service.py`、`builtin/spectral_analysis/providers.py`、`docs/development/plugins.md`、新测试 |
| 方案二 | 已实施；两轮评审发现的 5 处缺陷已修，第三轮复核结论可接受 | `builtin/crop_selection/{entry,manager,model}.py`、`builtin/slicing/path_pages.py`、`builtin/data/page_geometry.py`、`core/page_selections.py`（增量 `restore_entries`）、相关测试与 G4-005 记录 |
| 方案一 | 已实施 | `builtin/calibration/*`（路径页分支）、`tests/builtin/test_slice_calibration_path.py` |
| 方案三 | 已改用三线定标，曲线页服务评审发现的 6 处缺陷已修 | `builtin/calibration/*`、`builtin/spectral_analysis/curve_pages.py`（曲线页服务）、`builtin/spectral_analysis/{contexts,recompute}.py`（重算标记与门槛）、`builtin/canvas/geometry2d.py`（`CurveCanvasMapper`）、相关测试 |
| 1D 横轴裁剪 | 已实施，分段回归和实测数据离屏验收通过 | `core/crop_model.py`、`builtin/crop_selection/`、`builtin/spectral_analysis/`、`builtin/canvas/surfaces.py`、`builtin/persistence/service.py` 及相关测试 |

## 验收记录

### 2026-12-25 · 1D 曲线横轴裁剪

- 覆盖 EDC、Slice-DOS、Energy-DOS、通用曲线、曲线比较、对数曲线及通用曲线组。两条蓝色竖虚线按视口初始化，翻转时浮窗仍使用原始坐标。支持拖动、数值输入、`Esc` 取消和显式边界命令。1D 页不开放置空或多框选。
- 子页参数 `curve_x_crops` 逐步记录 `bounds` 和 `source_page_id`。每一步先重放来源页锁定的去噪，再按横轴截取。工程恢复时重映射来源页标识，在首绘前恢复去噪状态。旧版 `crop_regions` 保留原有语义。
- 严格架构守护 53 项、随附插件 2,104 项、集成 112 项、其余八个目录 1,426 项，共 3,695 项分段通过。覆盖不同采样、翻转、缩放、空区间、单点、连续裁剪、切帧后去噪边缘、数值与出版图导出，以及连续两次保存与恢复后的首绘。编译和隔离环境的启动冒烟检查通过。
- 补测稀疏采样后，默认内缩会丢掉全部有效点时改用完整可见区间，多条曲线仅剩同一个 X 时按视口分开两条线。补测后重新运行裁剪相关 156 项、严格架构守护 53 项和编译检查，全部通过。
- 使用默认 WSe₂ 实测数据做 Qt 离屏验收。0 fs 的 Energy-DOS 页面按 E 索引 88 至 160 裁剪，结果含 73 点，横坐标和强度与来源逐点一致。截图保存在 `.local/outputs/curve-crop-01a2acdb-visual/`。尚未在 Windows 原生桌面人工验收本次裁剪交互，尤其需复核窄窗口下的刻度可见性。本次未打包。

### 2026-12-25 · 1D 能量横轴三线定标

- 合成数据回归通过 74 项，覆盖 1D 单测 38 项、端到端 15 项、二维轴切片与路径页 21 项。检查了线身和手柄拖动、零点与间距的独立重置、E 翻转、图外零点箭头、缩放前后的线长与位置，以及来源同步、仅改本页和失败回滚。
- 严格架构检查 53 项、随附插件 2,048 项、集成 104 项、其余八个目录 1,418 项，合计 3,623 项分段通过。编译与隔离目录下的 `--smoke --no-external-plugins` 启动检查通过。
- 随附插件同进程运行遇到 Windows 原生访问冲突。分组定位到画布测试在切片定位器等待事件时进入 `context_menu._release_subscriptions`，根因未确认。按职责拆分后，画布 28 个模块共 278 项分四组通过。集成测试原先等待 1D 页不会保存的快照，期间进入自动更新失败弹窗并崩溃。改为断言曲线坐标映射就绪后，集成目录在正常配置下整组通过。
- 实窗命令为 `.venv\Scripts\python.exe scripts/validation/verify_path_and_1d_calibration.py --mode curves --output-dir .local/outputs/curve-lines/window2`。使用默认 WSe₂ 数据，Windows 原生窗口 1480×900，实际设备像素比 1.25。EDC、能级态密度、通用曲线、曲线比较、对数曲线、通用曲线组六类页面共 25 项通过。报告与截图位于上述本地目录。
- 首轮 EDC 重置检查失败，能级态密度页的零点确认未核对目标采样，比较页零点与初始间距线重合。已增加重置状态与目标位置核对，错开初始间距线后重跑。EDC 重置失败未复现，另补了确认前后重置的独立回归。
- 本轮未重跑路径页原生窗口与 150% 缩放专项，未进行维护者人工手感验收。

### 2026-12-24 自动化记录（改为三线前）

| 范围 | 命令 | 结果 |
|---|---|---|
| 严格模式架构守护 | `BANDSCOPE_INVARIANTS_STRICT=1 python -m unittest tests.architecture.test_pluginization_invariants` | 53 项通过 |
| 编译检查 | `python -m compileall -q bandscope plugins scripts tests start.py` | 退出码 0 |
| `tests/builtin` 全目录 | `python -m unittest discover -s tests/builtin -t .` | 2021 项通过 |
| `tests/integration` | 22 个模块各起一个进程 | 106 项全部通过 |
| 其余目录 | `discover -s tests/<dir> -t .`（kernel / core / processing / rendering / exporting / ui / plugins / release） | 139 / 284 / 175 / 219 / 232 / 91 / 213 / 20，全部通过 |

合计 3553 项（严格架构守护 53 + builtin 2021 + integration 106 + 其余目录 1373），全部通过。

新增测试：自定义页工具通道 12 项、内置 1D 面坐标映射 2 项、路径页裁剪/框选 34 项、路径页定标 8 项、1D 定标单测 37 项、1D 定标端到端 13 项（真实内核 + 真实曲线页服务 + 真实指针通道）、曲线页服务 20 项。

`tests/integration` 的目录级单进程跑在本机出现过原生访问违例（VTK/Qt 崩溃形态）；逐模块跑全部通过。对照实验（HEAD、仅本任务改动、仅其他会话改动、两者在干净工作树叠加、当前工作区）整模块均通过，崩溃发生在真实窗口自动化并发时段，未归因到本任务改动。`test_parity_flow_2_slices_and_views` 在 HEAD 上单独跑时出现过同样的崩溃，之后在当前工作区逐模块跑通过（6 项）。

### 2026-12-24 窗口验收（改为三线前）

脚本 `scripts/validation/verify_path_and_1d_calibration.py`，产物在 `.local/outputs/path-and-1d-calibration/`。严格门禁（应用窗口须为前台且未被遮挡）实跑：14 项通过、2 项未确认、7 项未验证。

- 路径页（通过）：三线模式与仅纵轴启用、横轴切轴禁用并提示、三线拖定间距写回来源 E、零点写回来源 E、同源页面 E 轴同步、裁剪/框选按钮可用、裁剪浮窗与序号锚、置空生成新子页并聚焦、置空区域数据为 NaN、置空区域截图为画布背景色、裁剪生成新子页并聚焦、框选可用且 Z1 带序号锚。
- 100% 缩放（通过）：正常窗口与窄窗口（880×600）下间距/零点浮框完整在屏幕内。
- 未验证：路径页定标按钮出现（该步窗口被遮挡）；当时 1D 六类页型的拖动、浮框、确认/重置与冻结副本同步——严格门禁因前台被用户窗口占用未放行，未用被遮挡截图判通过。
- 未确认：150% 缩放两项——子进程检查曾输出「通过」，但在写报告前因整窗截图内存不足崩溃；脚本已改为只截浮窗周边区域。
- 非取信调试观察（不作为验收结论）：带临时信任旁路的脚本副本跑过全量 A/B/C-100 均通过，只证明脚本驱动逻辑可用。
- 观察：校准工具在内置面与自定义页上按一次 Esc 都会收起浮框并退出工具（控制器未作为 Esc 持有者接入画布的两级退出），两类页面一致，属既有行为。

当次阻塞原因为应用窗口未持续处于前台且无遮挡。

- 复跑（18:28 起）：应用窗口未能取得前台，12 项交互检查判未验证，100% 缩放两项再次通过；150% 子进程启动超时，任务到 30 分钟上限被终止，未改善首次严格实跑的结果。

### 未执行 / 未验证

- 未提交、未推送、未发布、未改版本号、未打包。
- 冻结包验收：不涉及（未打包）。

### 已知限制

- shared 比较页里被上下文过滤的叠加曲线，在「冻结副本先写本页、来源提交失败」回滚时无法恢复原横轴（需要曲线页服务扩展写入槽位回报才能彻底解决）。
- 路径页空白页无法通过界面重新拖框（裁剪/框选入口明确报错，Agent 显式边界仍可用）。
- 路径页没有打开视图时，临时草稿的物理边界不归一化（序号锚保留，打开视图或提交时再归一化）。
- 手工构造 `[erase…, crop]` 参数绕过管理器时，空白页保持整页形状而不是裁剪窗形状。
- 1D 定标页指针移出坐标轴后手柄不再跟随到边缘。
- `calibration/solvers.py` 的提交路径不触发页面刷新。

## 未决事项与风险

- 风险：自定义页工具通道是宿主级改动，影响所有自定义页（含外部插件页），需保证未实现钩子的控制器行为不变。
- 风险（已核实机制）：路径节点按来源采样序号解释；段内采样数 = `max(2, ceil(段长 / 间距) + 1)`，间距取两轴中位步长的较小值（两轴无单位时为 1.0），见 `bandscope/processing/path_slice.py` 的 `MomentumCalibration.sample_spacing` 与 `sample_segment`。两轴同一步长的均匀动量定标不改变采样数，裁剪区与框选仍指向同一批采样；只改单轴步长会使采样数变化，此时序号锚只能夹持并记日志，无法保证同一物理范围。
- 计划中的行号引用在实施前未经运行验证，实施时逐项核实。

## 实施记录（2026-12-24）

- 子任务（方案四、方案二）运行在 DeepSeek 供应商上，中途因余额不足（402）中断；方案四已在其存活期间完成，方案二的核心源码与新测试文件已落盘但未验证，由主 Agent 接手完成验证与修正。
- 方案四：契约仅改 `PageViewController` 文档字符串；画布服务新增 `_wire_custom_page_tool_channel` / `_dispatch_custom_pointer`，自定义页控制器按 `hasattr` 提供 `set_overlay_items`、`map_viewport_to_data` / `map_data_to_viewport`（可选 `pixel_tolerance_data`、`map_viewport_to_data_unconstrained`）、`set_pointer_sink(dispatch, escape)`；`CurvesViewController` 全部实现。新测试 `tests/builtin/test_canvas_custom_page_tool_channel.py` 10 项通过。待评审确认：`render()` 由 `draw_idle()` 改为同步 `draw()` 的性能影响。
- 方案二修正：
  - `build_path_crop_context` 原来要求快照数组等于整页网格，已裁剪页拿不到上下文；改为按显示窗（`path_k_trim` / `path_e_trim`）取数，与裁剪模型「显示数组 + 逻辑窗口」口径一致。
  - `remap_geometry_params` 原来对路径页连 `axis_interval` / `axis_domain` 一并跳过，这两个键是来源物理坐标，已恢复换算；路径页只跳过顶层 2D 裁剪区与框选。
  - 测试期望按实测语义改写（阶段三 3 处「路径页禁用」旧断言改为「有数据源即可用」；新测试里动量定标改为两轴同一步长的均匀定标，采样数变化场景改为单轴步长变化）。
- 已知既有行为（本次未改）：来源动量定标不会换算路径页的 `path_nodes`，节点按采样序号解释，因此均匀定标下路径仍覆盖同一批来源采样。
- 方案一（路径页能量定标）已实现：`is_path_slice_snapshot` / `build_path_slice_context`、工具侧两个分支、槽位含 `builtin:path_slice`；新测试 `tests/builtin/test_slice_calibration_path.py` 8 项通过，既有定标测试通过，槽位断言已按新行为更新。
- 既有问题（已用 HEAD 独立工作树复现，与本次改动无关）：`test_slice_calibration_tool`、`test_calibration_phase4`、`test_calibration_plugin` 放在同一进程跑时，`test_calibration_phase4` 报「MomentumCalibrationDialog 已删除」；单独跑通过。
- 方案三按文件归属拆成两个并行子任务：定标工具侧（`bandscope/builtin/calibration/*`）与谱分析曲线页服务侧（`bandscope/builtin/spectral_analysis/*`），接口按本计划的 `read_curve_axes` / `write_curve_x` 定义固定；方案四与方案二各有一个独立评审在跑。
- 方案四评审后的修正：未实现钩子的自定义页不再被改光标（只有实现 `set_pointer_sink` 的控制器才同步工具光标，退出时恢复原光标）；契约与插件文档改为「视图关闭时由画布服务调用 `dispose()`」；多曲线页右键按下不再派发给工具；自定义页钩子异常由画布服务兜底；无活动工具时不派发指针事件。
- 方案二评审发现 3 处必须修的缺陷：定标后旧物理边界被误判为用户编辑导致序号锚丢失（临时草稿库也未归一化）；满页置空会生成无法渲染的子页；单采样宽的锚被强制扩宽并误报越界。已修复。
- 方案二复核又发现 2 处：手势拖拽仍用过期上下文重算锚（定标后拖框会裁错区域）；临时草稿恢复时不保留编号与活动编号。已修复（含 `core/page_selections.py` 的增量 `restore_entries`），另处理了弹窗重算锚后重发一致状态与删页清理临时草稿。测试文件增至 34 项，204 项相关回归通过。
- 曲线页服务评审发现 6 处必须修的缺陷（`generic_curves` 写入不校验单调性、shared 页可能写出 x/y 长度不一致的曲线、切片积分页写入无效、`e_flipped` 与渲染器口径不一致、`recomputable` 与提供者实际重算条件不一致、单位写入不同步标签），已修复。
- 方案三语义定稿：`recomputable` 以提供者上下文实际重算为准（无时间覆盖的 EDC / 能级态密度页按冻结副本处理，工具先写本页再写来源）；`recompute.py` 去掉了「冻结横轴与来源不一致就拒绝重算」的门槛，带时间覆盖的页会跟随来源 E 轴；上下文不带轴键的通用曲线 / 通用曲线组页，横轴角色按页面参数与标签解析，翻转判定仍与渲染器同源；切片积分页只读。
- 方案三的两处集成事实：内置 1D 渲染面不保存快照，单曲线页在生产中经曲线页服务取数；为此给 `BuiltinSurface2D.render_curve` 补了 `CurveCanvasMapper`（视口↔显示数据坐标），否则 1D 页无法拖动手柄与命中叠加层。曲线页服务已在 `spectral_analysis/plugin.json` 与 `product_manifest.json` 声明，定标插件声明可选消费。
