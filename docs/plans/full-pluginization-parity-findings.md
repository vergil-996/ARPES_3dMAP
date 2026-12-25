# BandScope 1.x → 2.0 全插件化差异总表（Phase 1 汇总）

## 目的与基准

本表把六个 Phase 1 差异分片合并为一份主清单，供 1.x → 2.0 业务功能与交互恢复任务排期、修码与验收使用。逐项证据、现版表现细节与讨论仍在各分片内（.local/outputs/parity/phase1/，不提交）；本表是索引与阶段路由，不替代分片。

- **对照基准**：v1.28.0（commit 5c32e19，只读解压于 .local/refs/v1.28.0）。
- **当前树**：HEAD be0e4fd + 工作区未提交改动。
- **工作区已有上一轮会话的部分恢复（均未提交、未实窗/未测试验证）**：builtin.shell/window.py 顶栏与状态栏重写、shell/slots.py 顺序表、shell/service.py 设置按钮与主题同步、新增未跟踪 shell/floating_toolbar.py；builtin.workspace/service.py 数据源摘要卡与改轴命令接线、workspace/widgets.py focused_view_widget；builtin.canvas/surfaces.py 首帧相机 reset 尝试（G3-002）；builtin.spectral_analysis/entry.py E/T 标签与提示；builtin.crop_selection/entry.py 框选/裁剪按钮样式；builtin.local_enhancement/widgets.py 卡片布局；builtin.display_controls 旋转盘弹出面板、相机 sink 与直方图刷新话题等。
- **来源分片与条目数**：G1-shell-workspace（38）、G2-data-calibration-persistence（42）、G3-canvas-display-controls（35）、G4-denoise-crop-enhancement-slicing（31）、G5-spectral-analysis-export（35）、G6-agent-updates-external-plugins（93），合计 274 项。
- **状态约束**：本汇总为文档只读整理，未运行 GUI、测试、外部程序或网络；分片内所有「已一致」为静态对照结论，不代表测试已通过；凡涉及真实窗口、真实模型/更新链路与外部插件运行态的结论以第 7 节为准。

### 如何阅读

1. 每条保留原分片编号（G1-001 … G6-093），可与分片逐条对照；本表不新增编号。
2. 分类口径：分片中所有「待修（…）」统一计为 **待修**；「已一致（有意保留的增强）」「已一致（含增强）」「已一致（静态）」「已一致（数据布局随 2.0 快照契约适配）」统一计为 **已一致**；「有意保留的增强」计为 **有意保留**；「需决策…」单列为 **需决策**（不计入待修，决策后再归阶段）；「未核实」单列。
3. 阶段归属只针对 173 项待修：每项恰好归入计划的一个阶段；重复记录与其主记录同阶段并在行内标注「重复/重叠，主记录 …」。
4. 第 4 节列出跨组重复/重叠并指定主记录；第 5 节列出现版测试固化的退化断言；第 6 节列必须保留的 2.0 新增能力；第 7 节列未核实项与外部依赖；第 8 节为 P0 阻断项。
5. 表中「旧版依据」列只保留 1.x 证据的前两处 file:line，完整引用见分片。

## 一、总览表

| 组 | 分片 | 条目数 | 待修 | 已一致 | 需决策 | 有意保留 | 未核实 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| G1 builtin.shell / workspace | G1-shell-workspace.md | 38 | 25 | 8 | 3 | 1 | 1 |
| G2 builtin.data / calibration / persistence | G2-data-calibration-persistence.md | 42 | 28 | 11 | 0 | 2 | 1 |
| G3 builtin.canvas / display_controls | G3-canvas-display-controls.md | 35 | 25 | 4 | 0 | 2 | 4 |
| G4 denoise / crop_selection / local_enhancement / slicing | G4-denoise-crop-enhancement-slicing.md | 31 | 19 | 9 | 0 | 2 | 1 |
| G5 builtin.spectral_analysis / export | G5-spectral-analysis-export.md | 35 | 27 | 5 | 0 | 1 | 2 |
| G6 builtin.agent / updates / 4 个外部插件 | G6-agent-updates-external-plugins.md | 93 | 49 | 25 | 0 | 16 | 3 |
| **合计** | 6 个分片 | **274** | **173** | **62** | **3** | **24** | **12** |

分类说明：G2「已一致」含 2 项「已一致（有意保留的增强）」（G2-033、G2-037）；G3-011 为「已一致（含增强）」；G6「已一致」含 6 项「已一致（静态）」（G6-058、G6-068、G6-070、G6-083、G6-090、G6-092）与 1 项「已一致（数据布局随 2.0 快照契约适配）」（G6-065）。合计校验：待修 173 + 已一致 62 + 需决策 3 + 有意保留 24 + 未核实 12 = 274。

## 二、阶段归属

仅统计待修项（173 项），每项只归一个阶段：

| 阶段 | 计划范围 | 待修项数 | 来源分布 |
| --- | --- | ---: | --- |
| 阶段 2「公共性能与刷新」 | 公共性能与刷新：加载至首帧卸载、刷新/预览/提交分层、重复渲染/计算、UI 线程工作、过期结果门控 | 15 | G1×1，G2×2，G3×12 |
| 阶段 3「操作入口与界面形态」 | 操作入口与界面形态：窗口/工具栏/菜单/快捷键/状态栏/页面树/视图网格/画布工具及其可见与启用规则、每视图状态 | 56 | G1×24，G2×3，G3×10，G4×11，G5×7，G6×1 |
| 阶段 4「业务分析流程」 | 业务分析流程：定标、轴分配、去噪、框选/裁剪、切片、局部增强、能谱分析的语义与数值 | 31 | G2×13，G3×2，G4×8，G5×8 |
| 阶段 5「输出、复现、Agent 与外部插件」 | 输出、复现、Agent 与外部插件：出版/数据导出、配方保存/重开、Agent 对话与会话、更新、4 个外部插件 | 70 | G2×10，G5×12，G6×48 |
| 阶段 6「验收补测」 | 验收补测：实窗复验、缺少的回归测试、未核实外部依赖 | 1 | G3×1（待修）；另 12 项未核实见 3.6 |
| **合计** | — | **173** | 173 项待修全覆盖 |

说明：阶段 6 的 1 项待修为 G3-002（未提交相机修复的实窗复验）；12 项分片「未核实」非待修，列于 3.6 供阶段 6 验收补测，不计入 173。G1-034~G1-036 为「需决策」，列于 3.7，决策后归入相应阶段。重复记录随主记录归阶段（如 G6-074 随 G5-001 归阶段 3、G5-033/034 随 G2-015/016 归阶段 4），不重复计数到其他阶段。

## 三、按阶段分组的待修条目表

### 3.1 阶段 2「公共性能与刷新」（15 项）

| 编号 | 责任插件/文件 | 一句话差异 | 旧版依据（file:line） | 处理建议 | 复验方法 |
| --- | --- | --- | --- | --- | --- |
| G1-014 | builtin.shell、builtin.workspace（service.py… | 主题切换一次点击触发 3 次整窗控件重刷 | theme.py:870-895；refactored_app.py:953-988 | 去重：set_theme 中 theme.changed 已触发同步回调即可，不要 else 分支再调一次… | 用计数器/计时包裹 apply_widget_theme 与 workspace.apply_theme 验证一次点击各 1 次… |
| G2-038 | builtin.data（service.py、loader.py） | 数据加载仍在 UI 线程同步执行（读盘/MAT 转换/登记/建页/首帧） | 计划 full-pluginization-parity.md（打开数据文件流程）；refactored_app.py（加载流程） | 按计划阶段 2 改为后台读盘/转换、界面线程完成登记与建页并支持取消/进度；本阶段仅记录差异，不在本轮实施。 | 真实窗口加载 .local/data/WSe2_step.npz，按计划记录“选定文件→首帧可操作”总耗时与界面最长无响应时间… |
| G2-039 | builtin.data、builtin.canvas（settings_page.py… | 切换计算后端不清缓存、不刷新视图、不同步 GPU 显示/状态栏 | settings_dialog.py:36-50；refactored_app.py:1827-1848 | 恢复：后端切换后清理相关缓存、同步 GPU 显示开关、通知外壳/画布刷新所有视图并更新状态栏；订阅方可按需要接入 refresh pipeline。 | 离屏：启动并加载 4D 生成视图缓存；在设置页把后端切到 CPU，断言 compute.active_backend()=="CPU"… |
| G3-006 | builtin.display_controls… | 「视角」卡片提交一次触发整页重算重绘 | refactored_app.py:1715-1776 | 恢复。把相机提交改为直接调用画布公开的「设置相机位姿」轻量接口（只改 camera + 裁剪范围 + render + 回读卡片）… | 性能/单测：spy compute_render_model 不被调用；相机提交后 surfaces.py:… |
| G3-014 | builtin.display_controls… | 直方图刷新改为 view_rendered 话题 + UI 线程全量快照重算（未提交） | page_render_control.py:204-205 | 改为按页 + 数据/显示签名缓存，数据或冻结范围变化才重算（恢复 1.x 统计缓存语义），移出 UI 线程或至少在 view_rendered 中复用快照并去重… | 单测：切换帧/区间后直方图更新且只计算一次；颜色/色带改动不触发数据重算；切页回到旧页显示正确统计… |
| G3-016 | builtin.display_controls… | 色阶/色带拖动无预览-提交分层、无合并与节流 | refactored_app.py:1912-1996；refresh_pipeline.py:109 | 恢复并接入调度器（或等价机制）：色阶/色带拖动走低优先级合并预览（只重算显示映射，不重新 capture_view_data），松手提交一次精确帧… | 单测统计拖动 N 次时 compute_render_model 调用次数与合并行为、松手只多一次精确调用… |
| G3-017 | builtin.canvas（service.py、surfaces.py） | 同一次更新多次提交 3D 渲染器（2 次体积 render + 3 次 plotter.render） | refactored_app.py:10150-10190 | 恢复 1.x 的「单次提交」不变量：set_snapshot 内不直接 render… | 给 volume_session.render 与 plotter.render 打桩计数… |
| G3-019 | builtin.display_controls… | 不透明度拖动预览与提交两路都即时整页刷新、无合并 | refactored_app.py:1912-1996 | 恢复拖动预览/松手提交分层与合并：拖动只发预览（低质量/仅显示映射复用冻结数据、按节流最新状态），松手再按最终参数做一次精确刷新… | 单测模拟连续拖动 50 次预览 + 一次提交… |
| G3-021 | builtin.display_controls（widgets.py、state.py） | 时间轴/轴区间条双重写回与 time_interval 两种格式 | refactored_app.py:9440-9470 | 只保留一条写回通路（建议 IntervalBinder 作为参数写入与刷新唯一入口… | 单测模拟一次拖动 preview 多次 + 一次 commit… |
| G3-022 | builtin.display_controls… | 帧滑块切换每 tick 双重写回并做整分辨率精确重算 | refactored_app.py:199；refactored_app.py:10137-10153 | 恢复时间预览语义：拖动中合并、仅重算最新帧/区间（缓存 strip/按需），使用预览质量（mapper 采样/必要的降采样），松手精确… | 合成 4D 大数组（>2.5M）拖动帧滑块，统计 capture/render 次数和 UI 线程阻塞时长… |
| G3-024 | builtin.display_controls… | 旋转工具每次预览写页面参数并整页重算、无比例守卫、无结果接受方 | canvas_overlay.py:261-267；refactored_app.py:8075-8115 | 保留未提交的紧凑按钮/弹出面板形态（与 1.x 工具栏 icon 形态一致，需视觉复验）；恢复比例相等守卫与拒绝归零语义… | 单测：比例不等时拖动被拒绝且角度归 0；拖动 N 次只产生受控的 compute/render 次数；切页/换视图后旋转角度按页恢复… |
| G3-029 | builtin.canvas… | 刷新调度器 RefreshCoordinator 零接入：同步写即刷新、无合并/质量/目标门控 | refactored_app.py:1912-1996 | 第 2 阶段核心任务：恢复可控的刷新协调（可以复用 1.x RefreshCoordinator，但把「显示映射只改渲染… | 引入后重跑 1.x test_refresh_target_gating.py 等价场景与 test_time_preview.py… |
| G3-030 | builtin.display_controls… | 显示类刷新仍重新 capture_view_data 并重算全部显示通道 | refactored_app.py:2430-2445 | 在页面/视图缓存最近一次 DataSnapshot 与 display_fields… | 单测 spy capture_view_data 与 resolve_display 在仅调色阶/色带时不调用 capture… |
| G3-031 | builtin.canvas… | 页面参数更新事件与显式 refresh 重绘职责重叠 | refactored_app.py:1912-1996 | 明确唯一刷新责任方（建议由画布/协调器统一响应页面更新事件，业务插件只写参数；或统一由显式 refresh 接口触发，事件仅做状态同步）… | 单测替换 compute_render_model/volume_session.render 计数，覆盖各插件写入路径… |
| G3-032 | builtin.canvas（service.py、surfaces.py） | 局部增强/显示钩子与 3D 渲染器重复提交（倍率未变仍重渲染） | refactored_app.py:10150-10190 | set_opacity_multiplier 未变化时直接返回（比较数组相等）；set_snapshot 与倍率应用合并为一轮… | 单测计数… |

### 3.2 阶段 3「操作入口与界面形态」（56 项）

| 编号 | 责任插件/文件 | 一句话差异 | 旧版依据（file:line） | 处理建议 | 复验方法 |
| --- | --- | --- | --- | --- | --- |
| G1-009 | builtin.shell、builtin.data（service.py） | 全局快捷键整体缺失（Ctrl+O / Ctrl+S / Ctrl+1 / Ctrl+W 等） | refactored_app.py:472-490；test_page_management.py:384-470 | 恢复。在 builtin.shell 里补齐命令与快捷键：builtin.data.load_source 加 shortcut="Ctrl+O"… | 新增 2.0 测试复刻 test_page_management.py:384-470 的焦点隔离与可见行数字切页… |
| G1-010 | builtin.data、builtin.workspace（ui_bridge.py… | 数据源切换器重复注册，可见规则/位置/别名编辑偏离 1.x | refactored_app.py:897-910；source_workspace.py:1480-1522 | 需先明确唯一入口归属：建议按 1.x 保留顶栏可编辑 SourceSwitcher（带单源徽标与 0/1 源隐藏规则）… | 0/1/2/3 源分别启动：核对顶栏/左栏只出现一个切换入口、位置、宽度动画、可编辑改名、空态文案；实窗截图对照 1.x。 |
| G1-011 | builtin.shell… | 状态栏内容偏离 1.x（页名变视图类型，缺锁定灯/坐标/数据信息/运行态） | refactored_app.py:992-1035 | 恢复。status_page 改为当前页标题（可经 shell 的 workspace_context 或 workspace.active_page() 读取）… | 实窗对照：空窗口状态栏；加载合成数据后核对状态栏各字段；在 2D 页移动鼠标看坐标；锁定区间看锁定灯… |
| G1-012 | builtin.shell、builtin.workspace（window.py） | 主窗口三栏布局与 1.x 不同，栏宽/页序持久化丢失 | refactored_app.py:766-816；result_workspace.py:250-333 | 恢复持久化：通过 shell 的 settings_store 保存/恢复 main_splitter（三栏）尺寸与右栏 328..420 限制… | 拖动栏宽后重启核对恢复；实窗对照 1.x 默认宽度比例；检查窄窗口下最小宽度与右栏上限。 |
| G1-013 | builtin.shell（service.py、theme.py） | 顶栏设置按钮 raisedButton 浮雕样式未生效 | refactored_app.py:934-943；test_3d_background.py:42-62 | 恢复… | 实窗比对设置按钮的渐变底色/hover… |
| G1-015 | builtin.shell（window.py、service.py） | 1D 结果页（曲线/瀑布等）整体隐藏悬浮工具栏 | refactored_app.py:1301-1353；test_canvas_overlay.py:585-608 | 恢复：把 "1d" 纳入可见视图类型，并由各工具贡献的 when 条件（如旋转仅 2d/3d、切片预设仅 3d 等）控制单个按钮… | 打开 1D 结果页（如二阶导/EDC），实窗确认悬浮栏出现且「导出结果」可用、不适用工具隐藏/禁用… |
| G1-016 | builtin.shell、builtin.slicing（slots.py… | 【汇总项】 悬浮工具栏缺 1.x 多项工具与「框选次栏」 | canvas_overlay.py:171-345；test_canvas_overlay.py:53-98 | 恢复。按视图补回缺失工具：重置视角、3D 预设与返回来源、显示坐标、图像翻转、专注画布（≥2 视图才显示，单视图隐藏在实现 G1-023 后可用）… | 逐项对照 tests/ui/test_canvas_overlay.py:53-98、366-402… |
| G1-017 | builtin.shell、builtin.slicing（slots.py… | 【总括项】 悬浮工具栏按视图/页面的显隐与启用条件未恢复 | canvas_overlay.py:1102-1145；refactored_app.py:5086-5133 | 恢复。为各贡献项补充 VisibilityPredicate/when（按 view_kind、page_kind、来源页是否为 3D、是否有数据）… | 复刻 test_canvas_overlay.py… |
| G1-018 | builtin.shell、builtin.crop_selection（slots.py） | 【与 G4-006/024 部分重叠】 悬浮工具栏顺序、尺寸与分组细节偏离 1.x | canvas_overlay.py:1082-1101；test_canvas_overlay.py:53-98 | 恢复 1.x 尺寸与顺序：普通工具按钮 28x26（icon 16）、预设 34x26；顺序恢复为 路径→框选→裁剪→导出 并补分组分隔线… | 实窗测量按钮尺寸/顺序/分隔线；按 test_canvas_overlay.py:53-98、366-402 编写 2.0 测试。 |
| G1-019 | builtin.shell（floating_toolbar.py、window.py） | 悬浮工具栏单实例无每视图状态记忆，拖动入口收窄 | canvas_overlay.py:588-607；test_canvas_overlay.py:683-781 | 保留单实例以简化宿主的同时恢复每视图状态：按 active view_id 保存/恢复（_user_ratio、各贡献控件 checked/enabled… | 双视图：A 拖动/展开面板/勾选后切 B 再切回，检查位置与状态互不串用；从浮窗背景拖动测试；实窗测边距 12。 |
| G1-020 | builtin.shell… | 旋转旋钮弹窗不随对话框让位，可能压住对话框并保留未提交输入 | canvas_overlay.py:840-881；test_canvas_overlay.py:1150-1268 | 恢复让位与恢复：浮窗隐藏时一并隐藏/收起其内所有弹出面板（由 shell 管理或由 RotationToolWidget 监听宿主/浮窗可见性和外来对话框）… | 实窗：展开旋转盘并键入未提交角度 → 打开设置窗口 → 检查圆盘不在最前、角度未被写入；关闭设置后检查恢复；配套观察模型角度值。 |
| G1-021 | builtin.shell… | 网格/放大几何变化后悬浮工具栏不重定位 | refactored_app.py:497-507；test_canvas_overlay.py:1006-1026 | 恢复：FloatingToolbarOverlay 以事件过滤器监听目标视图控件（或其祖先 ViewGrid）的 Resize/Move… | 实窗双视图：拖动工具条后放大/恢复，确认浮窗始终在聚焦视图内且位置比例正确；可加测试模拟目标 resize 触发 reposition。 |
| G1-022 | builtin.workspace… | 【主记录】 视图网格宿主胶水缺失（非活动视图按下、pending 放行、几何变化通知） | view_integration.py:23-74 | 恢复宿主胶水：注册 inactive press handler 处理缩略图折叠/展开；按实际渲染完成时机控制 end_pending… | 实窗双视图点击未聚焦视图缩略图按钮一次完成聚焦+切换；切换活动视图观察无旧画面闪现；缩放窗口时不残留迁移动画。 |
| G1-023 | builtin.workspace、builtin.shell（service.py） | 放大（专注画布）状态不随活动视图切换，且无 UI 触发入口 | refactored_app.py:1613-1683；view_grid.py:762-788 | 恢复：放大状态按「网格级」维护（全局一个 zoom 目标 = 当前活动视图），激活视图/页面变化时保持放大并跟随新视图；视图数 <2 自动退出… | 复刻 test_view_zoom.py:70-126、188-198 的 2.0 版本测试；实窗双视图点放大→点另一页→恢复多视图。 |
| G1-024 | builtin.workspace（service.py） | 关闭最后一个视图后丢失「当前页」与页面树当前行高亮 | result_workspace.py:957-980；test_view_workspace.py:152-169 | 恢复：把「当前页」与「活动视图」解耦（可在 _SourceState.current_page_id 或独立字段保留最后一次当前页）… | 单视图关 × 后检查页面树当前行仍在、再点击该页能恢复视图；更新对应 2.0 测试。 |
| G1-025 | builtin.workspace（service.py） | 删除分支后焦点回退规则与 1.x 不同 | result_workspace.py:1238-1246；test_page_management.py:120-135 | 恢复：删除前沿被删页/当前页的 parent 链求最近存活祖先（必要时回退到同源默认/根页），删除后激活该页（可复用 _prepare_display_page）… | 复刻 test_page_management.py:120-135 场景的 2.0 测试；实窗删除当前页祖先与顶层分支观察焦点页。 |
| G1-026 | builtin.workspace（service.py） | 级联删除/卸载源时页删除事件早于全部记录摘除 | result_workspace.py:1248-1280；test_page_management.py:304-383 | 恢复：先在内存中摘除全部待删记录（及视图/分组/标题/顺序），再按子→父顺序统一发布 PAGE_DELETED；批量删除合并为一次删除事务、只做一次回退与一次刷新。 | 新增测试：订阅 page_deleted 并记录回调时 workspace.get_page(x) 对其它待删页均返回 None… |
| G1-027 | builtin.workspace、builtin.data（service.py） | 删除根页=关闭数据源入口缺失，UI 无关闭/卸载数据源入口 | result_workspace.py:1213-1222；test_source_workspaces.py:619-638 | 恢复：根页可删除（已加载态）→ 调用数据服务卸载该源（source_close_requested 等价流程）… | 实窗删除根页观察是否关闭整源并回退到剩余源或空态；连续关闭所有源回到空窗口；核对切换器隐藏。 |
| G1-028 | builtin.workspace（service.py、page_tree.py） | 切换数据源不保存/恢复每源导航状态，搜索词泄漏到另一源 | result_workspace.py:568-589；page_tree.py:1115-1165 | 恢复：在 _SourceState 中保存 navigation 快照（源切换前 export、切换后 restore），包含搜索、展开、滚动、选择、分组展开… | 新增 2.0 测试：A 源输入搜索词并展开分支 → 切 B 源确认搜索为空且树完整 → 切回 A 确认搜索/展开/滚动/选择原样。 |
| G1-029 | builtin.workspace（service.py） | 同一页面可被绑定到多个视图（重复打开） | result_workspace.py:872-878；test_view_workspace.py:78-90 | 明确不变量：attach_page_to_view 若页面已存在于其它视图，应改为激活/聚焦那个视图（或明确允许重复并说明对画布/资源的影响）… | 测试：p 已在视图 A，open_empty_view 后 attach_page_to_view(empty… |
| G1-030 | builtin.workspace、builtin.slicing（service.py） | 第 7 个视图被拒绝时用户反馈弱化或丢失 | view_integration.py:15-17；test_view_workspace.py:92-105 | 恢复 1.x 提示：至少用明确警告（模态 QMessageBox 或带操作建议的持久提示）说明「已达到最多 6 个视图上限… | 6 视图下分别拖入第 7 页、点切片 XY、生成 EDC：核对提示内容/形式与是否丢失、页面确实登记在树中… |
| G1-031 | builtin.shell、builtin.workspace（window.py… | 契约槽位 page_tree.context_menu 与 settings.categories 未被真实界面消费 | page_tree.py:1578-1645；settings_dialog.py:30-36 | 二选一并保持文档一致… | 写探针插件向两槽位贡献一项，验证右键菜单/设置窗口是否出现；或确认契约文档说明其保留状态。 |
| G1-032 | builtin.display_controls… | 【与 G3-008 部分重叠】 底栏视图控件与悬浮工具栏不再共享同一控件/状态 | refactored_app.py:779-786；test_canvas_overlay.py:585-608 | 恢复单一状态源… | 2D/3D 页在底栏切换翻转/输入旋转角，检查画布、悬浮栏旋转按钮/tooltip、状态导出同步… |
| G1-033 | builtin.workspace、builtin.data（service.py） | 【重复，主记录 G2-008】 数据源摘要卡内容简化（缺后端/待确认/告警信息） | refactored_app.py:1075-1084；page_tree.py:973-1006 | 恢复：从数据源/轴分配状态读取 backend、assignment.summary()、needs_confirmation… | 加载缺轴/待确认数据，核对卡片显示「● 待确认」与告警 tooltip；正常数据核对 shape·后端… |
| G2-001 | builtin.data… | 打开数据自动建主页：标题/4D 参数/视图复用与 VIEW_LIMIT 反馈不完整 | source_workspace.py:1190-1216；test_source_workspaces.py:76-164 | 恢复 1.x 行为并定清单/多视图口径：自动建页应把标题对齐工作区去重后的源名；明确是切到已有视图还是新开视图（建议单视图时复用/切换… | 合成 4D 与静态 3D NPZ 各经顶栏打开一次，断言源数=1、页数=1、page_kind=builtin:home、标题=源名… |
| G2-008 | builtin.workspace、builtin.data（service.py… | 数据信息卡摘要字段不一致，且原地改轴后不刷新 | refactored_app.py:1074-1089；axis_assignment.py:219-241 | 恢复：由数据服务/工作区把 AxisAssignment.summary()、needs_confirmation、warnings… | 离屏加载合成 4D，断言卡片 source_meta 含 Kx:、Ky:、E: 与扫描名… |
| G2-009 | builtin.data、builtin.workspace（widgets.py… | 【重复，主记录 G1-010】 数据源切换器出现两个入口，顶部只读且丢失别名内联重命名 | refactored_app.py:906-909；source_switcher.py:30-129 | 需决策：要么只保留顶栏 1.x 风格切换器并补别名编辑/去重提示（删除左栏重复项），要么明确 2.0 左栏主切换器并撤掉顶栏 slot；无论哪种… | 启动真实/离屏窗口，断言页面可见的数据源切换控件只有 1 个（或明确记录双入口为有意增强）；对最终保留者执行别名编辑测试… |
| G3-001 | builtin.shell、builtin.canvas（surfaces.py… | 视角重置（「重置视角」）入口缺失 | canvas_overlay.py:242-245；refactored_app.py:1778-1785 | 恢复。在 canvas.floating_toolbar 增加 reset 动作（锚点如 anchor:tool.reset）… | 新增单测：创建 3D 视图、改相机姿态与翻转后调用重置，断言相机回到默认等轴且朝向与翻转一致、裁剪范围合法… |
| G3-003 | builtin.canvas（surfaces.py、render_core.py） | 相机修复残留：缺 ResetCameraClippingRange、_camera_initialized 不复位、换页/换包围盒不取景 | refactored_app.py:1725-1745 | 恢复。_apply_camera_pose/reset_camera_to_default 末尾调用 plotter.renderer.ResetCameraCli… | 单测模拟 set_snapshot 不同 shape/bounds 检查相机与裁剪范围；真实窗口在 3D 页保存相机→切页→切回… |
| G3-004 | builtin.canvas… | 相机 sink 回写内存态缺 page 维度与聚焦/绑定校验 | refactored_app.py:1406-1417 | 恢复 1.x 语义并保留「画布回读卡片」增强：sink 仅在视图聚焦且 page 与 view 当前绑定一致时同步… | 新增测试：两视图分别绑定两页，在非聚焦视图触发 _notify_native_camera，断言聚焦页卡片与存储不受影响… |
| G3-005 | builtin.canvas、builtin.workspace（service.py） | 相机在切页/切源/视图失焦时未持久化 | refactored_app.py:1178-1255 | 恢复。在视图失焦/解绑前把画布当前 pose 写回该页（经 display_controls 或 canvas 直接更新页面参数，且不触发整页重算）… | 真实窗口：3D 页拖动相机→切换另一页→切回，断言相机一致… |
| G3-007 | builtin.shell、builtin.canvas | 相机视角预设（3D / XY / XZ / YZ）入口缺失 | canvas_overlay.py:223-240；refactored_app.py:1589-1607 | 恢复（或经决策确认 2.0 切片工具覆盖后显式移除）。注意 1.x 的 xy 用 89.999° 避开极点退化。 | 单测各预设下 pose_from_vectors(position, focal, up) 角度符合；真实窗口点击预设核对相机与画面。 |
| G3-008 | builtin.display_controls… | 「图像翻转」入口缺失且 2.0 底栏开关未接线 | canvas_overlay.py:257-260；refactored_app.py:1161-1163 | 恢复。接回 switch_flip.toggled → 写页面参数 e_flipped（不重算原始数据… | 对照 1.x 测试：3D 切换两次相机回原姿态且 plotter.camera 只翻转一次、快照数组不变… |
| G3-009 | builtin.canvas… | 「显示坐标」入口隐藏并迁到设置页/右键菜单（需恢复等价入口） | canvas_overlay.py:253-256；refactored_app.py:1155-1159 | 保留增强（全局持久设置 + 右键/设置页入口），但按恢复计划在浮动工具栏恢复「显示坐标」按钮（绑定到同一 show_3d_axes 状态）… | 单测切换右键动作后 show_3d_axes 设置持久且 3D 面 show_axes 更新… |
| G3-010 | builtin.shell、builtin.workspace | 「专注画布」（单视图放大/还原）入口缺失 | canvas_overlay.py:328-334；refactored_app.py:1617-1629 | 恢复。在浮动工具栏增加可贡献按钮，可见条件 view_count >= 2，点击调用 workspace.set_view_zoomed… | 单测：1 视图隐藏/禁用、2 视图点击后 is_zoomed 变化且网格状态同步；真实窗口两视图、拖放、关闭到 1 视图验证状态复位。 |
| G3-020 | builtin.display_controls… | 【与 G3-013 相关】 右侧卡片顺序与折叠（order 并列 + 显示对象卡排在视角之前） | page_render_control.py:51-155 | 调整各卡 order 使其在 (order, item_id) 排序下复现 1.x 顺序（如相机 < 显示对象 < 色阶 < 不透明度 < 去噪… | 单测渲染侧栏槽位并断言顺序与可见性（2D/3D/无体积 3D）；真实窗口多视图对照截图。 |
| G3-028 | builtin.display_controls… | 【重复，主记录 G2-001】 数据加载自动打开主页的触发条件不一致（auto_open 仅界面路径为 True，未提交） | refactored_app.py（数据加载路径）；test_axis_assignment.py | 核实 1.x 自动开主页的触发范围；统一 load_source 默认与各入口（至少修改 shell 命令默认或明确参数透传）… | 单测：分别以 auto_open=True/False 调 load_source，断言首页/页面树/激活视图/标题… |
| G4-001 | builtin.crop_selection… | **【已恢复 2026-12-18】** 【主记录】 框选次栏缺失（三按钮：生成 EDC / 切片内强度积分 / 新增框选范围；E/T 被移入主工具条） | canvas_overlay.py:304-325；canvas_overlay.py:363-383 | 恢复。在 shell/canvas 提供「框选次栏」槽位（或由 crop_selection 用 widget_factory 建一个紧邻框选按钮的次栏面板）… | 新增/恢复测试断言：点击框选按钮后次栏可见且按钮文本顺序为 ['生成 EDC','切片内强度积分','新增框选范围']… **现状**：次栏由 `shell/floating_toolbar.py::FloatingSelectionPanel` 承载 `canvas.selection_toolbar`，显隐随聚焦视图的框选工具激活态，定位移植 1.x `_position_selection_panel`（全局坐标、紧凑布局、障碍避让、被遮挡延迟）；离屏测试 `tests/builtin/test_shell_selection_panel.py` 与真实窗口（点击框选后次栏位于工具条左侧、三项顺序 E/T/+）均已核对。本轮同时修掉「点开框选即崩溃」：根因是次栏定位调用 `QWidget.mapTo(非祖先)` 触发访问违例。 |
| G4-002 | builtin.spectral_analysis… | 【重复，主记录 G5-002】 框选次栏 E/T 按钮无逐页启用/禁用条件（有 source 即可用） | refactored_app.py:5080-5135；refactored_app.py:9543-9557 | 恢复。为 EDC/切片积分按钮增加与 1.x 等价的可用条件（页型 + 积分轴 + 扫描帧数）… | 合成数据分别建 home、XY/XZ/YZ 轴积分页、路径页、1D 页，断言按钮 enabled 状态与 1.x 规则一致… |
| G4-005 | builtin.crop_selection… | **【已恢复（先前实现，本轮核对）】** 裁剪/框选按钮无页型/数据可用性判定，路径页与空页仍可激活 | refactored_app.py:5103-5110；test_crop_controls.py:290-326 | 恢复。按钮/工具激活前按当前视图页面与数据源判定可用性，禁用路径切片页、无数据页与不可裁剪页… | 在路径切片页/空页点击裁剪与框选按钮，断言按钮未激活、无叠加层、无草稿；正常页可用。 **现状**：`CropSelectionManager._page_can_crop` 仍拒绝无数据源页，按钮 `enabled_when` 同步禁用。**2026-12-24 更新**：路径切片页已支持裁剪/框选（专用采样序号锚上下文 `build_path_crop_context`、页级 2D 裁剪/置空重放与 `builtin:path_slice` 可用性放开），原「拒绝路径切片页」表述被本次路径切片裁剪改动覆盖，见 `tests/builtin/test_crop_selection_path_slice.py`。 |
| G4-006 | builtin.crop_selection、builtin.shell（entry.py… | **【已恢复 2026-12-18】** 【与 G1-018 重叠】 框选/裁剪按钮尺寸 34×30、无 quiet 样式、accessibleName 为「框选」而非「框选范围」 | canvas_overlay.py:1082-1090；canvas_overlay.py:290-300 | 恢复。统一为 1.x 的 28×26 图标按钮、quiet 样式、accessibleName「框选范围」/「裁剪」与对应 tooltip… | 离屏 QWidget 断言 size()==(28,26)、accessibleName/toolTip、按钮顺序… **现状**：实窗核对框选按钮 28×26、accessibleName 与 tooltip 均为「框选范围」；视觉顺序 路径→框选→裁剪 由 `shell/slots.py::_FLOATING_TOOLBAR_VISUAL_ORDER` 保证（核对未改动）。 |
| G4-007 | builtin.crop_selection（entry.py、manager.py） | **【已恢复 2026-12-18】** 右键常驻 4 项（裁剪/置空/新建选区/移除当前选区）且无 when 谓词 | crop_integration.py:1-9；test_multi_region_interaction.py:249-263 | 恢复。移除这 4 个常驻右键项，或至少限定为「框选工具激活且命中选区」并在工厂内按上下文返回 None… | 在 1D 页、路径页与 2D 页分别右键，断言菜单不含裁剪/置空/新建选区/移除当前选区（除非按 1.x 规则在选区上提供）… **现状**：`crop_selection/entry.py` 不再向 `canvas.context_menu` 贡献动作，`plugin.json` 同步去掉该槽位，测试改为断言无右键项。**遗留**：2.0 画布右键仍会显示其它插件的分析项，1.x 工具模式下右键只出轴标题菜单——未对齐，需集成任务协调。 |
| G4-018 | builtin.local_enhancement（widgets.py） | 显示对象卡片头部新增「新建区域/删除区域」按钮 | page_render_control.py:60-83；test_local_enhancement_controls.py:841-868 | 需决策：若保留快捷按钮，需明确记录为增强并保持与 1.x 右键菜单语义一致；否则移除头部增删按钮… | 真实窗口对照 1.x 卡片像素/间距/图标；离屏断言按钮对象与顺序、显示对象下拉行为。 |
| G4-022 | builtin.slicing、builtin.shell（entry.py… | 【与 G1-016、G3-007 部分重叠】 切片页缺少「返回 3D」入口 | canvas_overlay.py:223-240；canvas_overlay.py:1133-1146 | 恢复。在悬浮工具条预设区增加「3D」按钮：3D 页作为相机预设（如 1.x _set_camera_view_preset）… | 新建 XY/XZ/YZ 页与裁剪页，断言返回按钮可见/可用、点击后激活正确源页；无有效来源时不显示或禁用；原生窗口验证。 |
| G4-023 | builtin.slicing、builtin.shell（entry.py… | 【主记录】 三个切片按钮（XY/XZ/YZ）无 view_kinds 谓词，2D 页也显示 | canvas_overlay.py:1133-1140；refactored_app.py:1589-1604 | 恢复。给三个切片动作加 VisibilityPredicate(view_kinds=("3d",))（并按来源状态决定是否显示返回按钮）… | 在 3D 页与各 2D 页检查悬浮工具条可见项；断言 2D 页不渲染 XY/XZ/YZ；点击无 toast。 |
| G4-024 | builtin.slicing、builtin.shell（entry.py… | 【与 G1-018 重叠】 切片预设按钮 tooltip 简化、无 nav_tab 34×26 样式、顺序位置变化 | canvas_overlay.py:223-240；canvas_overlay.py:346-355 | 恢复。补全 tooltip 文案，按 1.x 给预设按钮应用 nav_tab 样式（34×26），路径按钮使用折线图标与 1.x 提示并调整视觉顺序到框选之前。 | 离屏断言按钮文本/提示/尺寸与顺序；真实窗口与 1.x 截图对比。 |
| G4-025 | builtin.slicing、builtin.shell（entry.py… | 【主记录】 路径切片按钮在所有 2D 视图可见（未排除 XZ/YZ/路径页） | path_slice_integration.py:104-126；path_slice_integration.py:179-188 | 恢复。为路径按钮提供基于「当前页可作为 XY 路径来源」的动态可见性（可由 runtime 在切页/刷新时同步按钮可见性/可用性，或扩展谓词携带页型+轴条件）… | 切到 XY、XZ、YZ、路径、3D 页分别断言路径按钮可见性与 toggle_path_tool 结果；真实窗口验证。 |
| G4-027 | builtin.workspace、builtin.canvas（view_grid.py… | 【重复，主记录 G1-022】 未聚焦视图的定位器收起/展开按钮无效（未注册 inactive press handler） | test_slice_locator_pages.py:492-543；slice_locator_integration.py:417-421 | 恢复。在画布/外壳装配时注册 set_inactive_press_handler… | 新增测试复刻 1.x 这两条场景（未聚焦 view 的 collapse/expand 按钮、单元格本体点击）；真实窗口验证。 |
| G5-001 | builtin.spectral_analysis… | 【主记录】 右键「处理分析」子菜单不存在，分析项平铺根菜单且无页型条件 | refactored_app.py:9601-9626；test_integration_context_menu.py:153-331 | 恢复。由外壳或画布提供「处理分析」QMenu（空时不添加），spectral 的能级态密度/二阶导挂到该子菜单；单曲线操作保持顶层或按旧版分组。 | 合成数据下分别右键 3D 主页、XY 切片、DOS 结果页：断言「处理分析」仅在可用时出现且为子菜单… |
| G5-002 | builtin.spectral_analysis（entry.py） | **【已恢复 2026-12-18】** 【主记录】 悬浮工具栏 E/T 按钮常显，缺旧版逐页启用/禁用条件 | canvas_overlay.py:309-321；refactored_app.py:5080-5131 | 恢复。E 仅 home/轴积分页显示可用；T 仅含 >1 扫描帧且当前页为 home 或轴积分页显示可用（或恢复禁用态）；其他页面隐藏/禁用… | 对静态 3D、单帧 4D、普通 4D home、axis_index=0/1/2 的轴积分页… **现状**：`spectral_analysis/common.py::can_create_edc_page`（主页或 axis_index∈(0,1,2) 的轴积分页）与 `can_create_slice_dos_page`（另需扫描帧 ≥2）与 1.x 规则一致，本轮补 `tests/builtin/test_crop_selection_parity.py::SelectionPanelActionRuleTests` 逐页矩阵。 |
| G5-003 | builtin.crop_selection、builtin.shell | **【已恢复，见主记录 G4-001】** 【重复，主记录 G4-001】 框选次级面板与「新增框选范围」按钮缺失 | canvas_overlay.py:309-321 | 恢复（跨插件，需集成任务协调）：框选次级面板承载 E/T/新增框选范围，E/T 可用性按 G5-002。 | 真实窗口点击「框选范围」展开面板，核对三项顺序、图标、禁用状态及新增框选行为；或离屏测试查询面板子控件。 **现状**：真实窗口已核对三项顺序（生成 EDC / 切片内强度积分 / 新增框选范围）、新增范围 1→2、E 生成结果页。 |
| G5-004 | builtin.spectral_analysis（entry.py、runtime.py） | 「能级态密度」可用性条件错误（仅 has_source，1D/DOS/XY 页也显示） | refactored_app.py:9558-9559 | 恢复。用 predicate 按页型+页面参数（home 的 slice 轴、axis_integral 的 axis_index）判断… | 对 3D 主页、home XY 切片、X/Y/能量三种轴积分页、Energy-DOS 结果页、EDC 页构造右键菜单… |
| G5-005 | builtin.spectral_analysis（entry.py、runtime.py） | 「二阶导」可用性条件错误（仅 has_source，3D 主页/DOS/1D 页也显示） | refactored_app.py:9560-9566 | 恢复（与 G5-013 一并修）。 | 同 G5-004 组合检查菜单项出现性，重点覆盖 3D 主页、home XY 切片、X/Y/能量三种轴积分页、DOS 结果页。 |
| G5-006 | builtin.spectral_analysis（entry.py、runtime.py） | 「复制曲线/粘贴曲线/取对数」可见条件与文案偏离 1.x | refactored_app.py:4856-4890；test_curve_log.py:268-295 | 恢复。按视图（view_kind 1d/1d_comparison）与页型/剪贴板状态条件显示，文案恢复旧版或确认统一；菜单分组按 G5-001。 | 1D 单曲线、1D 比较、2D、3D、DOS 结果页分别检查三项可见性；空剪贴板/有效剪贴板分别检查粘贴… |
| G5-022 | builtin.export、builtin.shell（ui.py、entry.py） | 顶栏「导出」/「截图样式」入口缺失，出版图无生产入口，Ctrl+S 未绑定 | refactored_app.py:923-955 | 恢复。顶栏「导出」改为打开 PublicationExportDialog（按当前页冻结快照）；恢复截图样式入口（或确认隐藏但快捷键生效）并注册 Ctrl+S… | 真实窗口点击顶栏「导出」应打开出版图面板；离屏测试断言按钮 menu() 为空/点击走对话框，并断言 Ctrl+S 命令已注册… |
| G6-074 | plugins/edc_waterfall、builtin.canvas（entry.py… | 【重复，主记录 G5-001】 「处理分析」子菜单层级缺失（变为顶层菜单项） | refactored_app.py:9600-9626；test_integration_context_menu.py:190-201 | 由 canvas/shell 责任方在菜单装配层按锚点组创建「处理分析」子菜单并保持 order 排序… | 离屏 build_canvas_context_menu 检查顶层菜单存在文本为「处理分析」的 QMenu… |

### 3.3 阶段 4「业务分析流程」（31 项）

| 编号 | 责任插件/文件 | 一句话差异 | 旧版依据（file:line） | 处理建议 | 复验方法 |
| --- | --- | --- | --- | --- | --- |
| G2-010 | builtin.data（ui_controller.py… | 轴对话框缺候选单位/原始候选，改坐标键丢单位 | source_workspace.py:652-659；axis_assignment_dialog.py:262-282 | 恢复：数据服务新增只读出口（候选单位、原始候选与单位，仅内部调用不暴露给服务代理），build_axis_dialog 全量传入… | 新增离屏测试：加载带 kx_unit="Å⁻¹" 的 NPZ，打开对话框把 X 的坐标来源从 kx 改为“索引”再改回另一候选… |
| G2-011 | builtin.data… | 滑块停靠/整段平移设置仅存控制器内存，未作用于时间轴、不按源保存 | source_workspace.py:496-508；refactored_app.py:691-703 | 恢复：把设置归属到源（由工作区源记录或显示控件按 source 保存）… | 离屏集成：加载 4D → 对话框仅改 docking/pan 应用 → 断言无事件触发轴分配变更… |
| G2-012 | builtin.data、builtin.workspace（service.py） | 仅主页时原地重设轴不重建主页/不重映射页面坐标参数 | source_workspace.py:1124-1147；test_axis_assignment.py:192-208 | 需决策：若保留 2.0 多页架构的“原地改轴”，需对旧页面参数按新旧坐标做等价换算或引导重置（至少清理/重算主页相关区间与裁剪，提示用户）… | 离屏：加载 4D 打开主页并设 frame_index / crop_regions / axis_interval… |
| G2-013 | builtin.data（service.py、ui_controller.py） | 「作为新数据源打开」分支未登记工作区、未激活、无主页 | source_workspace.py:1103-1122；test_axis_assignment.py:210-231 | 恢复… | 离屏… |
| G2-015 | builtin.data… | 轴分配对话框缺「Kx / Ky 定标」「能量定标」按钮 | axis_assignment_dialog.py:45-48；source_workspace.py:663-672 | 恢复：由 builtin.calibration 通过公开扩展点/工厂向轴对话框贡献这两个按钮与信号（或由数据插件调用定标插件公开命令），保持 1.x 的按钮文字… | 离屏：加载合成 4D，打开 controller.build_axis_dialog()… |
| G2-016 | builtin.calibration、builtin.data（runtime.py… | 定标一律派生新源并落盘，未原位更新坐标/保留源页 | source_workspace.py:9；test_momentum_calibration.py:172-221 | 需决策 + 恢复：默认路径改回“原位定标”（数据服务增加原地坐标重映射事务，保留源 id/页面/选区… | 离屏/集成：加载 4D 并建分析页 → 从数据卡定标应用 → 断言 workspace.list_sources() 仍为 1… |
| G2-017 | builtin.calibration… | 定标派生新源后页面树/活动页状态错乱 | source_workspace.py:985-1057；test_momentum_calibration.py:172-221 | 随 G2-016 一并处理：若保留“派生新源”，登记后应建立主页并切换到新源（或保持旧源活动且不自动切换），活动页写回必须落到与定标记录一致的页面/来源… | 离屏集成… |
| G2-018 | builtin.calibration、builtin.data（runtime.py… | 定标未重映射页面几何（区间/域/裁剪）与选区 | source_workspace.py:863-983；test_momentum_calibration.py:172-295 | 恢复：在数据服务内实现原位坐标重映射事务，按 1.x 规则遍历当前源所有页面参数并换算受影响轴（含反向/重排序与失败回滚）… | 迁移旧测试 test_momentum_calibration.py:172-295… |
| G2-019 | builtin.calibration、builtin.data（runtime.py… | 定标快照取 source_raw 却应用源级去噪变换（科学正确性） | source_workspace.py:721-861；test_momentum_calibration.py:207 | 恢复：定标与定标导出必须取未变换的原始强度（include_source_transforms=False，或在快照中明确区分原始体与变换体并让定标只用原始体）… | 新增集成测试… |
| G2-020 | builtin.calibration… | 定标对话框未继承当前页能量切片/扫描帧 | source_workspace.py:721-738；test_momentum_calibration.py:151-159 | 恢复：打开对话框前从 workspace.active_page() 的参数（slice_axis/slice_index 或 slice_info… | 离屏：建主页并设 provenance.params={"frame_index":1,"slice_axis":2… |
| G2-021 | builtin.calibration（runtime.py、entry.py） | 定标对话框由模态子窗口改为非模态可多开，无父窗口与关闭联动 | source_workspace.py:740-799；test_momentum_calibration.py:402-421 | 需决策：若保持非模态（2.0 新交互），至少加单实例（同一时刻只允许一个某类定标框，或聚焦已有）、设置 parent=主窗口 并给失败/无可定标快照一个通知… | 离屏：连续两次执行打开命令，断言对话框数（按最终方案：单实例复用或 2 个独立实例明确记录）；无源时触发打开… |
| G2-023 | builtin.calibration、builtin.data（runtime.py… | 定标后「恢复自动分配」无法清回定标前坐标 | axis_assignment_dialog.py:377-383；source_workspace.py:692-700 | 随 G2-016 恢复原位定标：原位更新时保留原始文件候选/单位快照，使对话框“恢复自动分配”能真正清除定标坐标；派生新源模式则明确它是独立文件… | 迁移 test_momentum_calibration.py… |
| G2-024 | builtin.data、builtin.canvas（ui_controller.py… | 提交绘制比例后不刷新视图、不重取景 3D、不同步旋转禁用 | source_workspace.py:620-641；drawing_ratio.py:374 | 恢复：set_drawing_ratio/reset_drawing_ratio（或控制器提交路径）发布源级显示更新事件/经外壳刷新该源全部视图… | 离屏… |
| G3-013 | builtin.display_controls… | 【锁语义与 G4-015 重叠，主记录 G4-015】 色锁与色带复制/粘贴入口归属及「全部显示对象」全局锁语义 | page_render_control.py:62-86；refactored_app.py:3259-3265 | 需决策并在 G3 与 local_enhancement 组之间对齐：恢复 1.x「锁定全部强度范围」与色带复制粘贴入口/语义… | 对照 1.x test_display_style_controls.py 与 test_local_enhancement_contr… |
| G3-033 | builtin.display_controls… | 3D 显示通道 spacing/opacity_unit_distance 与 metadata 来源不一致 | refactored_app.py:10138-10148 | 统一 spacing 来源… | 单测：设置非默认绘制比例、裁剪、旋转三种状态… |
| G4-003 | builtin.spectral_analysis（contexts.py… | 【重复，主记录 G5-009】 切片内强度积分未要求至少两个扫描帧（单帧仍生成 1 点结果） | refactored_app.py:9487-9497；refactored_app.py:9550-9556 | 恢复。在 compute_slice_dos_curve 与 create_slice_dos 中要求 array.shape[3] > 1 并给出明确错误… | 单元测试：输入 shape=(2,3,4,1) 与 shape=(2,3,4,2) 分别断言拒绝/成功；UI 测试按钮禁用。 |
| G4-004 | builtin.canvas… | **【已恢复（先前实现，本轮核对）】** 框选/裁剪模式下 Esc 未按两级退出（先关浮窗、再退工具） | crop_integration.py:464-490；test_crop_controls.py:357-375 | 恢复。允许画布 Esc sink 先询问活动工具/浮窗：浮窗可见时优先关浮窗并保留工具，否则再 deactivate_tool；工具未激活时不消费 Esc。 | 参照 1.x 测试构造真实 QKeyEvent：Esc → popup 隐藏且 active_tool 仍为裁剪… **现状**：`canvas/service.py::_handle_escape` 先关可见浮窗、再停用工具、无工具不消费；`tests/builtin/test_canvas_phase3_restoration.py::EscapeTwoLevelTests` 覆盖，本轮未改动。 |
| G4-008 | builtin.crop_selection… | 3D 裁剪子页首帧不继承源视图相机（inherit_camera_from 被移除） | crop_integration.py:953-960；refactored_app.py:1480-1535 | 恢复。执行 3D 裁剪时从活动视图抓取当前相机姿态写入子页参数，并在新 3D 视图首次出体积时消费一次（同包围盒沿用、不同则保方向重取景）。 | 先旋转 3D 视图再裁剪，断言结果页相机方向与源一致（可用相机状态单测 + 原生窗口首帧截图）。 |
| G4-015 | builtin.local_enhancement… | 局部增强锁定按钮由全局锁定变为单区锁定，show_all 下不可用 | page_render_control.py:60-83；refactored_app.py:3229-3272 | 恢复全局锁定语义（背景 + 全部区域各自范围；显示全部下可用；删除区域释放全局锁；按钮名称/提示回到 1.x），或如保留「单区锁定」新增能力… | 创建两区域，点击锁定后断言每个区域 locked_range 为各自实测范围、背景范围被冻结、show_all 下可切换… |
| G4-016 | builtin.local_enhancement（entry.py、widgets.py） | 局部增强右键菜单缺「显示全部增强区域」、多出锁定项且标签不同 | enhancement_integration.py:1046-1073；test_local_enhancement_controls.py:349-411 | 恢复「显示全部增强区域」勾选项与 1.x 标签「添加局部增强区域」「删除增强区域「label」」（未命中不显示删除）… | 右键命中/未命中区域、有/无区域时断言菜单项文本、勾选状态与启用状态… |
| G4-017 | builtin.local_enhancement… | 复制/粘贴色带未置顶、未命中色带时仍常驻（禁用项而非不显示） | enhancement_integration.py:1198-1226；test_local_enhancement_controls.py:1347-1370 | 恢复。命中的色带操作优先插入菜单前部或通过 canvas 的「置顶插入」机制；未命中色带时工厂返回 None 不显示。 | 合成右键分别命中色带/空白，检查动作文本、顺序与 enabled；触发复制后粘贴变可用… |
| G4-020 | builtin.local_enhancement（state.py… | 局部增强区域上限 32 且到顶静默返回 None | enhancement_integration.py:396-437 | 需决策：保留上限时给出明确提示并禁用新增入口；若 1.x 无视觉/性能问题则移除此上限。 | 循环调用 add_region 至 33 次，断言第 32 次后行为（提示/禁用/拒绝）与文档一致。 |
| G4-026 | builtin.slicing（path_tool.py、runtime.py） | 路径工具单击/双击语义改变（单击首节点立即闭合，缺延迟改名） | path_slice_integration.py:249-291；test_path_slice.py:201-241 | 恢复 1.x 的单击延迟（双击间隔）改名/闭合语义，或明确决策保留「双击才改名」但至少避免单击首节点立即闭合干扰双击首节点改名；在文档标注。 | 模拟 press 首节点后立刻 double_click：断言无多余闭合点且发出改名；press 非首节点后等待双击间隔断言改名请求… |
| G5-009 | builtin.spectral_analysis（contexts.py… | 【主记录】 切片内强度积分未要求至少两个扫描帧 | refactored_app.py:9487-9496；test_selection_slice_dos.py:301-325 | 恢复。runtime/provider 在创建前检查扫描轴帧数 >1；入口按 G5-002 禁用。 | 构造 shape=(...,1) 的 4D 数据执行 T/命令，断言拒绝且不建页；静态 3D 同样拒绝且入口禁用… |
| G5-010 | builtin.spectral_analysis（contexts.py… | 切片内强度积分 2D 无有效选区可退回整图，且存在未绑定变量缺陷 | refactored_app.py:8846-8869；test_selection_slice_dos.py:168-189 | 恢复。2D 页要求存在且激活的 2D 选区（axes 与 plot axes 一致），无则拒绝；修复 context_2d 未定义缺陷；禁止无选区整图求和。 | 轴积分 2D 页分别“无选区 / 有错误 axes 选区 / 有正确选区”执行 T/命令，断言前两种拒绝且不建页… |
| G5-011 | builtin.spectral_analysis（runtime.py… | 切片内强度积分 2D 选区/法向范围未冻结、结果不随来源重算 | refactored_app.py:8834-8948；test_selection_slice_dos.py:139-166 | 恢复旧版冻结来源+逐帧重算模型（或在 2.0 契约下等价的来源快照 + 区间重算绑定）；至少需在页面参数中记录并保留选区/法向/裁剪链元数据，保证导出与复现一致。 | 按 1.x test_selection_slice_dos.py… |
| G5-014 | builtin.spectral_analysis（runtime.py… | 3D 主页二阶导被拒绝，缺 X/Y/E 方向选择与取消不建页 | refactored_app.py:9143-9168；test_second_derivative.py:76-177 | 恢复。支持 3D 来源与 X/Y/E 方向选择对话框（取消不建页），按坐标间距计算 3D 结果并生成 3D 二阶导页/导出；2D 切片路径保留现有行为。 | 迁移 test_second_derivative.py:76-177：对 -(q^2) 已知曲率数据分别选 X/Y/E… |
| G5-017 | builtin.spectral_analysis | 二阶导页面内阈值控件缺失（仅命令/Agent 可设） | test_second_derivative.py:179-311；refactored_app.py:9268-9271 | 恢复旧版阈值控件（或经显示控制插件提供参数写回）… | 真实窗口打开二阶导页找到阈值控件，拖动后阈值与渲染/导出同步… |
| G5-020 | builtin.spectral_analysis（runtime.py） | 取对数：generic_curve 页不支持、部分非正值曲线处理不同 | refactored_app.py:4649-4734；test_curve_log.py:158-223 | 恢复对通用单曲线/曲线组的一致性（至少 generic_curve 单曲线页）… | 对 generic_curve 正曲线执行取对数应生成页；对“一条有效+一条全负”的比较页执行取对数应按旧版拒绝… |
| G5-033 | builtin.data、builtin.calibration | 【重复，主记录 G2-015】 轴分配对话框定标入口缺失（仅记录证据） | axis_assignment_dialog.py:176-191；test_momentum_calibration.py:136-150 | 恢复入口到「重新分配轴」对话框（保留 calibration 插件的独立能力），并修订该断言为存在定标按钮且信号可用。 | 打开重新分配轴对话框检查三个按钮与信号；点击进入定标对话框并取消，断言工作区不变。 |
| G5-034 | builtin.calibration、builtin.data | 【重复，主记录 G2-016】 定标另建新源 vs 旧版保留原源并更新页面几何（仅记录证据） | test_momentum_calibration.py:161-222；test_energy_calibration.py:212-281 | 恢复旧版默认原位应用（保留源/页面/重映射几何），把“派生新源”作为单独选择并保留其测试为显式路径；区分两套断言语义。 | 迁移旧版 test_momentum_calibration.py:172、test_energy_calibration.py… |

### 3.4 阶段 5「输出、复现、Agent 与外部插件」（70 项）

| 编号 | 责任插件/文件 | 一句话差异 | 旧版依据（file:line） | 处理建议 | 复验方法 |
| --- | --- | --- | --- | --- | --- |
| G2-005 | builtin.data… | 顶栏「打开数据」不接受 .bsview.json 复现文件 | refactored_app.py:8300-8309；blender_recipe_integration.py:22-32 | 恢复：在数据打开入口识别 .bsview.json 并转交 core.persistence 的 load_recipe（或让外壳命令先分派）… | 离屏启动后给 OpenDataButton.file_picker 返回一份 Schema 8 .bsview.json… |
| G2-026 | builtin.persistence（service.py、entry.py） | 保存范围改为整个工作区全部源/页面（1.x 只冻结目标页及祖先） | view_recipe_integration.py:176-250；test_view_recipe_roundtrip.py:246-265 | 恢复单图复现语义：按目标页（活动页/导出快照的 source_page_id）收集祖先链，只写该链页面及其依赖来源/处理记录… | 构造双源三页（home + 目标分析页 + 无关页），保存/导出旁车后读取 JSON，断言 pages 只含目标链… |
| G2-027 | builtin.persistence（service.py、view_recipe.py） | 配方写入原始数据机器绝对路径（1.x 剥离并 SHA-256 重定位） | view_recipe.py:520-621；view_recipe_integration.py:272-294 | 需决策 + 偏恢复… | 保存后读取 JSON 断言不含源绝对路径字符串、含 sha256/身份字段；把原 NPZ 移走并修改内容后载入… |
| G2-028 | builtin.persistence、builtin.canvas（service.py… | Schema 8 未冻结相机/显示/区间/时间/轴标题/处理链/结果/环境/出版草稿 | view_recipe_integration.py:176-250；test_view_recipe_roundtrip.py:95-130 | 恢复：把 1.x view_state（相机/相机位姿/色阶与显示风格/不透明度/区间与时间/绘制比例与间距/轴标题/视图限位）… | 离屏/真实窗口：加载 4D 建主页（含 2D/3D 视图），调整相机（面板+鼠标各一次）、色阶、旋转、轴标题、裁剪/区间、时间帧… |
| G2-029 | builtin.persistence（view_recipe.py、codec.py） | Schema 8 无 state_digest/出版校验/来源完整性校验 | view_recipe.py:78-85；view_recipe_integration.py:567-581 | 恢复… | 新增测试… |
| G2-030 | builtin.persistence（service.py、entry.py） | 载入配方非新源事务、原地加页、无重定位/确认/预检，失败保留已加载源 | view_recipe_integration.py:272-321；test_source_workspaces.py:710-745 | 恢复：配方载入作为新源事务（先在隔离状态完成来源定位/摘要校验/全部页面预检，成功后再原子登记新源+页面+视图，失败/取消不新增源不改现场）… | 离屏集成：已有源 A+分析页时载入含 A 的配方 → 断言源数 +1（或按最终方案），新源页面 ID 与旧源不重叠，旧源页面不变… |
| G2-031 | builtin.persistence… | display_state 仅信封透传不参与恢复，鼠标相机不入页面参数 | view_recipe_integration.py:493-534；test_view_recipe_roundtrip.py:95-197 | 恢复：定义 2.0 页面/视图显示态的冻结与恢复接口（export_view_state/restore_view_state 已被控制器部分实现… | 离屏：建立 3D 主页并用鼠标/命令改相机与色阶，保存配方再载入新运行时，断言相机位姿与色阶与保存画面一致… |
| G2-034 | builtin.persistence… | 出版图「同时保存复现文件」默认必失败（快照 view_recipe=None） | publication_export.py:289；recipe_export.py:19-68 | 恢复：由持久化/导出协作从快照同一时刻冻结目标页及其祖先、当前相机/显示/区间/标题/环境/处理链/结果，写入 snapshot.view_recipe… | 离屏/真实窗口：在 3D 主页和 2D 分析页分别打开出版图窗口… |
| G2-035 | builtin.persistence（entry.py） | 配方菜单/命令忽略失败回执、无错误提示，文件对话框不复用共享对话框 | refactored_app.py:8401-8406；view_recipe_integration.py:272-321 | 恢复：保存/载入后检查回执并向用户展示成功/失败（toast 或消息框）；载入成功若有缺失插件占位应对用户可见（保留占位页并提示）… | 离屏：替换文件对话框返回不可写路径/非法 JSON 路径/取消，触发菜单动作，断言出现错误提示（toast 或消息框文案）且现场不变… |
| G2-036 | builtin.persistence（view_recipe.py、service.py） | 旧 Schema 1–7 迁移后视图/相机/环境/结果不再恢复到运行时 | view_recipe_integration.py:323-337；test_view_recipe_roundtrip.py:95-197 | 恢复旧格式的等价打开体验… | 取 v1.28.0 tests/support/view_recipe.py 生成的 schema 7 文档（或旧导出样例）… |
| G5-013 | builtin.spectral_analysis（runtime.py… | 能级态密度导出缺时间区间元数据，标题/默认名不同 | test_energy_dos_time_integral.py:47-66；refactored_app.py:10534-10561 | 恢复。构建 Energy-DOS 导出时补入当前时间索引/时间区间元数据与 scope 信息；标题与默认文件名按旧版规则恢复（或明确记录为有意统一）。 | 设定时间区间后创建 Energy-DOS，导出 npz/txt 并回读断言 time_range（或 time）与数值同页… |
| G5-016 | builtin.spectral_analysis（providers.py… | 二阶导 2D 导出载荷键/轴序/元数据不同于旧版 | refactored_app.py:10741-10815；test_export_payloads.py:68-87 | 恢复旧版二维载荷键/轴序/元数据与矩阵表格格式；3D 路径随 G5-014 一并恢复；若保留新键需同时输出兼容别名并在计划中记录。 | 用合成 2D 二阶导导出 npz/mat/csv/txt 并回读核对键名、形状、坐标与阈值/时间元数据… |
| G5-018 | builtin.spectral_analysis（runtime.py… | 复制曲线不再冻结单图复现来源（recipe_id / source_path） | refactored_app.py:4496-4525 | 恢复（经 core.persistence 公开契约冻结单页配方 ID）或明确降级并记录；至少导出/复现不应依赖不存在的 recipe_id。 | 复制单曲线，检查剪贴板快照字段及粘贴后比较页 base_curve/origin… |
| G5-023 | builtin.export（ui.py、exporting.py） | 悬浮「导出结果」由数据导出改为格式菜单（含默认样式图片） | refactored_app.py:1144-1153；canvas_overlay.py:296-304 | 恢复悬浮按钮为数据导出（export_current_result 规则，可在 core.export 之上实现）；图片导出统一回到出版图面板… | 在 EDC/Energy-DOS/Slice-DOS/二阶导页点击悬浮导出，核对保存对话框默认名、过滤器、写出内容… |
| G5-024 | builtin.display_controls… | 数据导出页面覆盖与载荷缺口：home 不可导出、轴积分仅 NPZ 且键/元数据缺 | refactored_app.py:10492-10525；test_export_payloads.py:20-40 | 恢复主页/轴积分页的数据导出格式与载荷（或由 builtin.export 在 core.export 服务层按页型数据快照提供旧版规则）… | 在主页与轴积分页分别导出 mat/npz（及适用 txt/csv）并回读，检查 sample 形状/裁剪、keys… |
| G5-025 | builtin.export（ui.py、service.py） | 保存对话框无默认名/标题、单格式过滤、已存在文件覆盖必失败 | refactored_app.py:4973-4984；test_tabular_export.py:11-40 | 恢复。数据导出对话框按页型给标题/默认名/多过滤器，允许覆盖确认后以 overwrite=True（或直接走原子覆盖）写入… | 离屏测试 mock QFileDialog 检查传入标题/默认名/过滤器；对已存在文件确认覆盖应成功且旧文件在失败时不被破坏… |
| G5-026 | builtin.spectral_analysis（exporting.py… | 1D 数据导出 TXT/CSV 写出器与旧版不同，比较/对数索引布局被截断 | tabular_export.py:126-263；test_tabular_export.py:55-110 | 恢复。TXT/CSV 统一走 bandscope.exporting.tabular_export（矩阵网格、注释、8g、NaN 处理、原子写）… | 对单 EDC、per_curve 比较页、多曲线 log 页、二阶导 2D… |
| G5-027 | builtin.spectral_analysis（runtime.py… | 1D 导出缺 scope/区域元数据与默认标题/文件名 | refactored_app.py:11033-11042 | 恢复。三个创建路径冻结来源域信息；导出模型补 data_scope_id/label（或 ROI 边界）与时间/区域元数据；恢复页型默认标题/文件名。 | 对带 ROI 裁剪源和完整源分别创建各结果页并导出，回读断言 scope/ROI/时间/区域字段与对话框默认名。 |
| G5-028 | builtin.export（service.py、blender.py） | 出版图快照使用默认相机/显示态、空 delay、无 view_recipe（3D） | publication_export.py:174-305 | 恢复。经工作区/画布公开契约读取并冻结页面当前相机、显示样式（colormap/levels/opacity/enhancement/background）… | 切换相机/色阶/时间帧后捕获快照… |
| G5-029 | builtin.export（service.py、exporters.py） | 出版图快照 1D/2D 载荷简化；多曲线自定义页取来源数据而非曲线 | publication_export.py:477-700 | 恢复。让页型提供者显式提供出版快照/载荷契约（而不是依赖 DataSnapshot 推断），为比较/对数/通用曲线组与 1D/2D 页面保留完整上下文与显示状态… | 对 EDC、Energy-DOS、Slice-DOS、曲线比较（per_curve/shared）、log 多曲线… |
| G5-030 | builtin.export（publication_dialog.py… | 图片与复现文件成对写出默认必失败（快照无 view_recipe，缺真实快照回归） | recipe_export.py:18-78；publication_dialog.py:2009-2055 | 恢复。先恢复快照的 view_recipe（见 G5-028/029），再以同一时刻快照做图片+配方成对导出；补默认勾选成功/失败/回滚测试… | 真实/集成测试：勾选复现文件导出 PNG 到新路径与已存在 sidecar 路径，回读 json 与图片… |
| G5-035 | builtin.updates | 【重复，主记录 G6-042】 自动更新失败静默 vs 旧版提示与三天不再提示（仅记录证据） | update_controller.py:394-412；test_update_auto_check.py:75-147 | 恢复自动失败提示 + VPN 代理提示 + 三天 snooze；保留后台静默检查逻辑；修订“fails_silently”断言并迁移旧版 snooze 测试。 | 模拟断网自动检查，断言出现自动失败提示（含代理提示/额外按钮）、记录时间；点击后 3 天内不再弹窗但仍会到期检查… |
| G6-001 | builtin.agent（dialog.py） | 窗口分区与整体布局 | agent_dialog.py:526-572 | 恢复 v1 三栏分区与控件相对位置；2.0 新增的模型服务/导出/目标行/MCP 行作为可收起扩展融入原布局。 | 离屏比对 dialog.findChildren 与各控件 mapTo(dialog, ...) 坐标/尺寸… |
| G6-002 | builtin.agent（dialog.py） | 会话搜索缺失 | agent_dialog.py:551-558 | 恢复会话搜索框与标题/条目匹配逻辑，过滤时保留存储顺序与当前选中行。 | 补回 v1 的搜索用例（p.search.setText("第") 后标题顺序/当前行不变）；窗口输入中文与英文关键词检查过滤结果。 |
| G6-003 | builtin.agent（dialog.py） | 切换/刷新会话时滚动位置丢失 | agent_dialog.py:2000-2030 | 刷新时保留滚动条值（或增量更新行）；恢复 v1 测试断言。 | 构造 40+ 会话，固定列表高度 160，切换行前后断言 verticalScrollBar().value() 相同。 |
| G6-004 | builtin.agent（dialog.py） | 会话右键菜单内容、顺序与空白区行为 | agent_dialog.py:2065-2077 | 恢复 v1 三项的文案、顺序与定位语义（空白区不弹、不改当前会话）；「标记未读/已读」作为 2.0 未读能力可保留但放在分隔线之后并仅在有效行上显示… | 离屏发送 QContextMenuEvent 验证空区返回 None、点击非当前行后当前会话不变… |
| G6-005 | builtin.agent（dialog.py） | 左栏出现「删除」按钮与重复的新建入口 | agent_dialog.py:547-549 | 移除左栏「删除」按钮与重复的新建入口，仅在左栏顶部保留 v1 的「新建会话」；删除只走右键菜单并加确认。 | 断言 findChildren(QPushButton) 中不含「重命名」「删除」且新建按钮只有一处；原生窗口视觉核对。 |
| G6-006 | builtin.agent（dialog.py） | 删除会话无二次确认 | agent_dialog.py:2089-2099 | 恢复确认对话框（文案沿用 v1），确认前不关闭会话。 | 注入拒绝/接受的确认回调分别断言会话保留/删除且当前会话切换行为符合 v1。 |
| G6-007 | builtin.agent（dialog.py、runtime.py） | 新建空白会话立即落盘、可重复堆积 | agent_dialog.py:2051-2057 | 恢复未保存新会话的临时语义（persist=False，离开/切换时丢弃空会话），或至少阻止重复创建空白会话；保留运行中允许新建并行会话的 2.0 能力。 | 连续点新建只出现一条空会话；切换离开后空会话消失… |
| G6-008 | builtin.agent（dialog.py） | 会话条目文本与提示差异 | agent_dialog.py:2000-2030 | 会话标题保持 v1 文本结构，把「未读/模式/当前」放到右侧小标记或提示中，避免与未完成标记混淆；提示补回 tokens。 | 检查 session_list.item(i).text()/toolTip() 与 v1 用例；未读/未完成/当前三态实窗截图区分。 |
| G6-009 | builtin.agent（dialog.py、controller.py） | 运行中未锁定工作模式 | agent_dialog.py:867-879 | 在 controller.set_work_mode 与对话框 set_mode 双层按 v1 的 _work_mode_locked 规则加锁（paused 时允… | 新增单测：running/waiting 时切换被拒且 session.work_mode 不变、文本保留… |
| G6-010 | builtin.agent（dialog.py） | 工作模式控件形态由气泡菜单变为两个复选按钮 | agent_dialog.py:672-699 | 恢复气泡+互斥菜单形态与并排布局（保留 2.0 的两模式语义与锁定规则）；若产品决定保留按钮形态则列入有意差异并更新旧版用例。 | 断言 work_bubble 类型、文本「… ▾」、_work_menu() 动作 checkable/exclusive 与锁定状态… |
| G6-011 | builtin.agent（dialog.py） | 运行中可关闭内置模式芯片 | agent_dialog.py:1236-1288 | 恢复运行中禁止关闭内置模式芯片（暂停/done/stopped/idle 可关）及提示。 | 模拟 running 时点击 计划模式 芯片不调用 set_builtin 且按钮禁用；paused 时调用成功。 |
| G6-012 | builtin.agent（dialog.py） | 缺少暂停/继续按钮（暂停与恢复不可达） | agent_dialog.py:748-750 | 恢复暂停/继续按钮（含暂停态文案、可用性与 pause/resume 分发），保留 2.0 的文本意图兜底。 | 离屏 running→点击「暂停」→断言 controller.pause 调用且按钮变「继续」→再点调用 resume… |
| G6-013 | builtin.agent（dialog.py、widgets.py） | 发送/停止合并圆按钮与上下文占用环缺失 | agent_dialog.py:751-760 | 恢复圆形发送/停止切换按钮与 _ContextRing 占用展示（保留 2.0 独立的 error 重试可用性）… | 断言空闲时图标发送、运行时停止且点击分发 stop、暂停时仍是停止；占用环数值与 controller.usage 一致。 |
| G6-014 | builtin.agent（dialog.py） | 输入区工具行（＋Skill 菜单、模型、授权下拉）缺失/移位 | agent_dialog.py:731-798 | 按旧顺序恢复输入区内的「＋」、模型、思考强度、授权下拉框、占用环与发送键。 | 检查工具行顺序、菜单文本和授权切换。在旧版最小宽度下比对输入框与发送键。 |
| G6-015 | builtin.agent（dialog.py、controller.py） | 思考强度缺少 xhigh、未持久化、未按官方服务禁用 | agent_dialog.py:738-747 | 恢复六档选项与持久化、按 DeepSeek 官方服务启禁用的规则；若模型层确实不支持 xhigh 需在控制器与提示中一致说明（需决策）。 | 离屏断言 6 项文本/数据与默认 max；切换提供商时 enabled/tooltip 变化；重开 dialog -effort 保持。 |
| G6-016 | builtin.agent（dialog.py、settings.py） | 三档授权入口与创作风险提示移出对话窗口 | agent_dialog.py:736-742 | 恢复可操作的三档授权下拉框，与设置页使用相同的授权状态。 | 验证「插件制作 + 始终允许」的风险提示，切换授权不停止任务，滚轮不改授权。 |
| G6-017 | builtin.agent（dialog.py） | 斜杠候选替换文本、去留与焦点变化 | agent_dialog.py:1509-1536 | 恢复片段替换为 /名称、普通 skill 仅添加以及选择后回焦；若保留 toggle 需在 2.0 文档与测试中明确并避免误删已选 skill。 | 离屏输入 帮我 /e 分析 回车断言文本变为 帮我 /EDC 积分 分析 且 set_skills 只追加… |
| G6-018 | builtin.agent（dialog.py、controller.py） | 普通 Skill 发送成功后不自动清除 | agent_dialog.py:1575-1597 | 发送成功时清空普通 skills（失败不清），保留内置模式至任务完成；同步更新 2.0 测试。 | 模拟 send 成功/失败分别断言 controller.skills 与芯片行状态；连续发送两条消息检查第二条未携带旧 Skill。 |
| G6-019 | builtin.agent（dialog.py） | 芯片行位置、长名称省略与换行 | agent_dialog.py:278-357 | 恢复 composer 内芯片行、省略+tooltip 与流式换行；无芯片时隐藏且不占空间。 | 构造 3 个长名 Skill，断言标签以「…」结尾且 tooltip 为全名、窄宽度下高度增加、隐藏时布局计数回到 2。 |
| G6-021 | builtin.agent（dialog.py、widgets.py） | 对话流跟随滚动与选区保持 | agent_dialog.py:2221-2267 | 恢复 follow 阈值与 _selecting 判断；增量刷新时只更新新增/变化条目而非整体重建，保留滚动条值与用户选区/折叠状态。 | 离屏生成 100 条消息，上滚 5 行后追加 delta/事件断言滚动条不变… |
| G6-022 | builtin.agent（dialog.py） | 工具调用行不可点击定位工具历史 | agent_dialog.py:2127-2139 | 工具行改为可点击按钮，点击定位并展开右侧对应项；刷新工具历史时保留用户选中行（除非有新项且用户未手动选择）。 | 离屏构造两条工具条目，选中第 1 条后触发 refresh 断言选中仍为第 1 条；点击对话流工具行断言右侧面板展开且定位到该条。 |
| G6-023 | builtin.agent（dialog.py） | 工具调用历史面板形态与信息 | agent_dialog.py:815-858 | 恢复默认隐藏 + 头部「工具调用 (n)」开关与每条折叠视图，补回来源/耗时；详情内容可保留 2.0 JSON 方式但去掉截断或提供完整查看。 | 初始断言面板隐藏，添加工具后按钮文本「工具调用 (1)」，点击展开且对应折叠块可展开；检查含 origin/duration 信息。 |
| G6-024 | builtin.agent（dialog.py） | 恢复条按钮文案与位置 | agent_dialog.py:646-662 | 恢复按钮文案「继续」与恢复条位置（保留 2.0 的差异列表与卡片功能）。 | 离屏设置 _restorable_pending，断言按钮文本与 y 坐标位于输入框上方；点击分别调用对应 controller 方法。 |
| G6-025 | builtin.agent（dialog.py、controller.py） | 发送失败缺少提示与设置跳转 | agent_dialog.py:1556-1598 | 恢复失败码→提示映射、凭据类错误打开设置页、失败保留输入与选择；补充无反馈场景的提示。 | 注入返回 failure("missing_credentials")/failure("busy") 的 controller stu… |
| G6-026 | builtin.agent（dialog.py、export_dialog.py） | 运行中会话导出未禁用 | agent_dialog.py:2847-2854 | 需决策：若保留并行运行中导出，需冻结会话快照并保证一致性；否则恢复 v1 的运行中禁止导出规则。 | 模拟运行中点击导出，断言要么被禁用并提示，要么导出的快照不含半写条目；空闲导出解压校验内容与脱敏。 |
| G6-027 | builtin.agent（runtime.py、dialog.py） | 删除运行中会话未收尾控制器 | agent_dialog.py:2089-2099；agent_dialog.py:2886-2908 | close_session 中取出并 stop()/close() 对应 ChatController、从 _controllers 删除并清理监听… | 单测：创建运行中会话并记录 controller… |
| G6-028 | builtin.agent（runtime.py） | 会话列表上限 64 隐藏旧会话 | agent_dialog.py:1970-2030 | 去掉硬截断或提供分页/加载更多，至少保证旧会话可被访问与搜索。 | 构造 70 条会话断言列表包含全部或可滚动加载到第 70 条；搜索命中第 65 条之后标题。 |
| G6-029 | builtin.agent（dialog.py、runtime.py） | 并行会话后台推进失效：窗口定时器只推进当前会话 | agent_dialog.py:480-487 | 保留并行会话增强，但把 tick 调度上移到运行时/独立调度器… | 离屏（fake transport 延迟完成）启动 A 在第 1 页运行 → 切到 B 打开第 2 页 → 等待多拍断言 A 状态推进/… |
| G6-042 | builtin.updates（controller.py） | 自动检查更新失败被静默吞掉 | update_controller.py:394-412 | 恢复 v1 自动失败告警与 _source_failure_hint 文案、手动失败不弹免打扰；修订冲突断言为「自动失败可见、免打扰期内静默但检查继续」… | 注入失败 service 与假 QMessageBox/snooze，断言自动失败调用告警且给出来源相关提示… |
| G6-043 | builtin.updates（controller.py、service.py） | 三天失败免打扰未接入控制器与界面 | update_controller.py:47-58 | 接入失败免打扰：自动失败未免打扰才弹窗；点击「三天内不再提示」调用 service.snooze_failure()；不据此跳过检查；手动失败直接提示。 | 假时钟分别测… |
| G6-044 | builtin.updates、builtin.shell（controller.py… | 设置页处于活动状态时未暂停自动检查 | update_controller.py:333-336 | 接入页面活动态（设置窗口页切换时调用 _set_active，控制器在 check_automatically 中跳过活动页自动检查）；手动检查不受影响。 | 单测模拟 page active=True 时 check_automatically() 返回 False… |
| G6-045 | builtin.updates、builtin.shell（service.py… | 切换更新源不刷新对应插件目录，也不清理旧源状态 | update_controller.py:125；refactored_app.py:4806 | 在插件管理器/目录面板订阅 builtin.updates.source_changed（或在获知源变更时）清空旧源在途请求与目录快照并重新拉取对应源目录… | 隔离设置下切源并断言发出 source_changed、插件面板丢弃旧目录并向新源发起 fetch、目录展示来源为新源… |
| G6-046 | builtin.updates（service.py、controller.py） | 服务层切换更新源缺少忙碌保护 | update_controller.py:177-186 | 在 service 层（或 controller 暴露的 guard）加忙碌拒绝并返回可提示回执，页面据回执显示状态；保留页面禁用。 | 假线程 busy 时直接调用 service.save_settings(SOURCE_GITHUB)/set_source 断言拒绝且… |
| G6-059 | plugins/flat_band_opacity… | 全局单份状态串页、多 3D 视图共用同一倍率 | entry.py:81-83 | 状态按 page_id（或 view_id→page_id）保存/读取；活动页无参数时回到该页默认（无增强）而非沿用上一页… | 新增用例：页 A 配 1 条平带，切到页 B 断言倍率全 1 且面板为空；再开两个 3D 视图分别显示 A/B 断言各自倍率不同… |
| G6-060 | plugins/flat_band_opacity… | 【与 G3-029/G3-017 重叠】 面板每次变更同步刷新全部视图，拖动/滚轮产生额外重绘 | entry.py:149-151；refactored_app.py:1912-1963 | 仅刷新显示当前活动页且表面类型为 3D 的视图；把连续参数变更交给合并调度器（拖尾预览+松手精确刷新，或 16~50ms 合并）… | 用计数 stub canvas 记录一次滚轮事件触发的 refresh_view 次数与视图集合（应不含无关 2D/非当前页视图）… |
| G6-061 | plugins/flat_band_opacity（entry.py、canvas.py） | 从显示钩子重建的能量轴缺单位/标签且长度变化后不更新 | entry.py:41-72 | 钩子路径不要在缺单位时覆盖/新建轴，或扩展钩子/画布传递能量轴元数据（unit/label/source/roi），并始终用最新轴刷新面板… | 单测先调用 hook(energy, range) 断言面板仍显示正确单位/采样间距；切换不同长度能量轴源后断言面板单位… |
| G6-062 | plugins/flat_band_opacity（entry.py） | 新版本 schema 警告与恢复失败提示丢失 | entry.py:117-140 | 恢复 schema 更高警告与恢复失败 toast（保留现有设置），导入预设与页面恢复共用同一路径。 | 传入 {"schema": 999,...} 断言出现警告提示；传入损坏 state 断言状态保持并提示。 |
| G6-066 | plugins/integral_demo（entry.py） | 防重复运行的句柄竞态 | panel.py:93-111 | _on_task_finished_main 中仅当 handle is self._handle（或 task_id 匹配当前）时才清 _handle 与更新 r… | 用可控 FakeHandle/FakeCompute：启动任务 1→cancel→立即启动任务 2→再投递任务 1 完成回调… |
| G6-071 | plugins/integral_demo（entry.py） | 卡片在所有 2D 视图显示（含非 MAP_2D 页） | plugins/integral_demo/plugin.json（capabilities）；entry.py | 用 page_kinds 或自定义 predicate 限制到有 2D MAP 数据的页型（至少排除一维曲线/空白页）… | 分别焦点在 3D 页、true 2D 结果页、曲线页、空白 2D 页断言卡片显隐与运行按钮/提示；原生窗口右栏位置核对。 |
| G6-073 | plugins/edc_waterfall（entry.py） | 菜单项出现在所有带来源的页面（缺少页型/擦除过滤） | derived_host.py:65-91；refactored_app.py:9568-9598 | 槽位可见性改为仅 page_kinds=("builtin:axis_integral","builtin… | 离屏构建 XY/XZ/YZ 切片、矩形裁剪积分页、带擦除页、普通 3D 主页、曲线页的右键菜单，断言仅合法页出现且顺序正确… |
| G6-076 | plugins/edc_waterfall（entry.py） | 输入构造未校验页型、axis_index 缺省与擦除区域 | derived_host.py:65-91 | build_waterfall_input 增加：page_kind ∈ {"builtin:axis_integral","builtin… | 参数化单测覆盖：X/Y 积分页（含 crop 页）通过；XY/XZ/YZ 切片页、无 axis_index 的 MAP_2D 页… |
| G6-077 | plugins/edc_waterfall（settings_page.py… | 「保存为新建默认值」与「应用到当前瀑布图/当前页」缺失 | entry.py:58-107；derived_host.py:117-145 | 恢复「保存为新建默认值」显式保存（设置页草稿+保存/取消，或至少提示自动保存已替代）；实现「应用到当前瀑布图」… | 设置页改手动步长→取消后设置未变、保存后仅影响新建；打开已有瀑布图改步长点「应用到当前瀑布图」断言页面参数与重绘曲线/采样索引更新… |
| G6-080 | plugins/edc_waterfall（waterfall_page.py） | 瀑布结果页绘制与显示细节差异 | refactored_app.py:7285-7330 | 按 v1 恢复能量轴降序/翻转显示、k 值标签、统一的配色与标题/边距规则；为渲染异常保留上次成功图并加「当前参数无法计算」提示… | 构造升序/降序/带 E 翻转的瀑布参数页，原生窗口对照 v1 截图（k 标签、方向、标题/坐标轴范围）… |
| G6-084 | plugins/voxel_swarm_intro（entry.py、swarm.py） | 「粒子数」设置失效：实际始终 60000 粒子 | entry.py:129-133 | 让 runtime 在构建 SwarmSource 时按 params.clamped().points 对 payload targets/weights 做确定… | 单测：设置 points=1000/60000/200000 分别触发 intro/exit/migrate… |
| G6-085 | plugins/voxel_swarm_intro（entry.py… | 设置保存默认值/关闭丢弃语义丢失，面板提示失实 | entry.py:97-127 | 设置页改为草稿+「保存为新建默认值」与关闭/取消丢弃（或至少在页面提供保存/恢复按钮并停止每次改动落盘）；同步面板提示文案；若决定延续 2.0 自动保存… | 改参数但不保存关闭重开断言回到上次保存值；保存后新 runtime/重启保持；面板提示与实际按钮一致；补单测。 |
| G6-086 | plugins/voxel_swarm_intro（entry.py） | 页面状态/复现文件重新携带参数并覆盖当前设置 | entry.py:275-281 | 恢复 v1 约定：export_state 返回 {}、restore_state 忽略页面参数；如 2.0 确需兼容保存… | 构造带 params 的旧页面/复现载荷调用 restore_state，断言 runtime.params 与设置存储不变… |
| G6-087 | plugins/voxel_swarm_intro（entry.py… | 快速切换数据源时旧动画不停止，叠加层残留到时长结束 | entry.py:283-285 | 画布在源变更/视图卸载/页面失活时发布可识别的取消事件（或给 payload 稳定 source_token 并发送新事件种类）… | 可控时钟/假 layer：启动 intro 后模拟同视图换 source/关闭视图，断言旧 run 立即 clear/release… |
| G6-088 | plugins/voxel_swarm_intro（entry.py… | 事件 token 每次随机导致同类动画可叠加、互不替换 | entry.py:139-145 | 画布提供稳定… | 假时间轴连续触发两次 intro（或 exit）：断言第二次启动时第一次 layer 已 clear/release… |

### 3.5 阶段 6「验收补测」（待修 1 项）

| 编号 | 责任插件/文件 | 一句话差异 | 旧版依据（file:line） | 处理建议 | 复验方法 |
| --- | --- | --- | --- | --- | --- |
| G3-002 | builtin.canvas（surfaces.py） | 3D 首帧相机未取景（3D 体积不可见的直接根因；未提交修复待实窗验证） | refactored_app.py:1489-1516 | 保留未提交修复并在隔离环境用 WSe2 实窗复验像素级可见性；同时补齐 G3-003 的残留问题。 | 真实窗口加载 .local/data/WSe2_step.npz，创建 {"frame_index": 12} 主页… |

#### 3.6 阶段 6 的未核实项（非待修，共 12 项，供验收补测）

| 编号 | 责任插件/文件 | 未核实内容 | 复验方法 |
| --- | --- | --- | --- |
| G1-038 | builtin.shell、builtin.workspace | 真实窗口/离屏不可验证的表现 | 使用 .local/data/WSe2_step.npz 原生窗口对照 1.x，检查单/双视图、拖动/缩放/弹窗遮挡、主题切换时延… |
| G2-042 | builtin.workspace、builtin.canvas（service.py… | 切源后相机/控件/选区/插件默认状态隔离在 2.0 新多视图架构下未核实 | 按旧测试 test_source_workspaces.py:166-603 场景迁移到 2.0 离屏集成… |
| G3-012 | builtin.canvas（axis_title_controller.py… | 轴标题控制器与 2D/3D 标题编辑入口 | 对照 1.x test_axis_title_integration.py 写 2.0 集成测试；真实窗口右键 3D 标题核对菜单项。 |
| G3-023 | builtin.display_controls（entry.py） | 轴区间条仅 2D 视图可见，3D 主页的单层切片/区间控件缺失待核 | 构造主页 3D slice_info 页与 3D 轴积分页，断言底栏控件出现、区间写入 params 并刷新… |
| G3-026 | builtin.canvas（slice_locator.py… | 切片定位器（SliceLocator）迁移到每视图宿主 | 对照 test_slice_locator_pages.py 与 2.0 已有切片定位器测试… |
| G3-034 | render_core.py、local_enhancement.py | 2 分量体积通道在非 GPU mapper / 大数组下的可见性未核实 | 离屏（@requires_opengl）渲染 2 分量大体积（>500k 体素）并读取映射器/像素… |
| G4-013 | builtin.denoise… |  | 合成数据添加 Gaussian 节点并等待 applied，导出/保存会话，重新实例化插件并 restore_state… |
| G5-031 | builtin.export（ui.py、blender.py） | Blender 工程/批量导出（真实 .blend 与外部软件未验证） | 使用假 Blender 可执行文件/夹具跑 test_export_blender_export.py… |
| G5-032 | builtin.export（publication_dialog.py… | Illustrator (.ai) 导出与外部程序调用（未核实） | 在安装/不安装 Illustrator 两种环境运行现有 output-options 测试并真实导出 .ai 回读。 --- |
| G6-020 | builtin.agent（dialog.py） | 窄窗口下输入区可用性 | 原生窗口 620×640、640×680、800×600 截图并断言发送/输入/＋可见且在窗内。 |
| G6-089 | plugins/voxel_swarm_intro（entry.py） | 关闭视图后的动画清理 | 原生窗口或带真实 overlay service 的集成测试：播放入场中关闭 3D 视图，断言定时器停止… |
| G6-091 | plugins/voxel_swarm_intro（entry.py） | 动画期间界面控件响应 | 原生 3D 窗口 WSe2_step.npz 下播入场/迁移动画，同时拖动右侧滑块/切换页面… |

#### 3.7 需决策项（3 项，未计入待修与阶段）

| 编号 | 责任插件/文件 | 待决策差异 | 旧版依据（file:line） | 决策要点 | 复验方法 |
| --- | --- | --- | --- | --- | --- |
| G1-034 | builtin.workspace（service.py） | 换源时工作区视图集合语义改变（跨源保留旧源视图 vs 1.x 仅当前源视图） | result_workspace.py:568-652；test_source_workspaces.py:166-223 | 需决策：若保留 2.0 跨源视图，应明确页面树/状态栏如何反映「非活动源视图的页面」，以及切换源是否应只切换当前页视图而保持其它源视图… | 双源多视图往返实验：记录视图集合、活动视图、当前页、页面树内容、放大状态… |
| G1-035 | builtin.shell、builtin.data（settings_dialog.py） | 设置分类命名/顺序与页面归属变化 | settings_dialog.py:29-90 | 「核心服务提供者」作为 2.0 增强保留… | 实窗打开设置窗口对照 1.x 截图；按 key 打开 plugins/updates/agent/general 页面验证定位。 |
| G1-036 | builtin.shell（window.py、test_shell_slots.py） | 主窗口标题缺少版本号 | refactored_app.py:398-400 | 需决策：若恢复「BandScope vX.Y.Z」标题需同步修订测试断言；若保留简化标题（版本在状态栏可见），在计划中标注为有意差异并说明理由。 | 启动实窗查看标题栏；运行 test_shell_slots 核对断言。 |

## 四、跨组重复/冲突

同一底层缺陷被两个及以上分片记录时，以「主记录」为准实施与计数；重复记录保留编号并跟随主记录阶段，修订测试时按同一修复验收。

| 主题 | 主记录 | 重复/重叠记录 | 口径说明 |
| --- | --- | --- | --- |
| 框选次栏缺失（生成 EDC / 切片内强度积分 / 新增框选范围） | G4-001 | G1-016、G5-003 | G4-001 为完整记录（三按钮顺序/开合）；G1-016 是悬浮工具栏缺多项工具的汇总；G5-003 侧重频谱侧入口缺失 |
| 「处理分析」子菜单缺失、分析项平铺 | G5-001 | G6-074 | G5-001 给出 1.x 条件与完整菜单规则；G6-074 是 edc_waterfall 侧同一现象，菜单装配由 canvas/shell 统一修复 |
| 轴分配对话框缺「Kx / Ky 定标」「能量定标」入口 | G2-015 | G5-033 | G2-015 为数据/定标所有权主记录；G5-033 仅记录测试冲突证据 |
| 定标默认派生新源 vs 1.x 原位更新并重映射页面几何 | G2-016 | G5-034（几何重映射另见 G2-018） | G2-016 主记录应用语义；G5-034 为测试固化证据；几何/选区重映射由 G2-018 跟踪 |
| 自动更新失败静默 vs 提示与三天免打扰 | G6-042 | G5-035（免打扰接入见 G6-043） | G6-042/G6-043 为 updates 所有权主记录；G5-035 仅记录测试冲突证据 |
| E/T 按钮常显、缺逐页启用/禁用条件 | G5-002 | G4-002（入口归属另见 G4-001） | G5-002 为 spectral 所有权主记录；G4-002 补充 1.x 按钮状态证据 |
| 切片内强度积分未要求至少两个扫描帧 | G5-009 | G4-003 | G5-009 主记录（含 runtime/contexts 位置）；G4-003 为同缺陷的重叠记录 |
| 数据加载自动打开主页的触发条件/建页行为 | G2-001 | G3-028 | G2-001 覆盖标题、4D 参数、视图复用与 VIEW_LIMIT 反馈；G3-028 仅记录 auto_open 触发条件，二者同修 |
| 数据源切换器双入口与别名编辑 | G1-010 | G2-009 | G1-010 给出入口归属/可见规则完整方案；G2-009 为 data 侧重复记录，决策结果应一致 |
| 数据源摘要卡内容缺失/原地改轴不刷新 | G2-008 | G1-033 | G2-008 字段与刷新规则更完整；G1-033 为 shell 侧重叠记录 |
| 非活动视图按下处理器/定位器收起展开按钮 | G1-022 | G4-027 | G1-022 为宿主胶水主记录；G4-027 是其定位器按钮子项与 1.x 测试映射 |
| 图像翻转入口缺失与底栏 switch_flip 未接线 | G3-008 | G1-032（部分） | G3-008 主记录翻转入口/语义；G1-032 另覆盖底栏与悬浮工具栏共享 rotation/flip 状态 |
| 悬浮工具栏缺 1.x 工具（重置视角/预设/显示坐标/翻转/专注画布/返回 3D） | G3-001、G3-007、G3-008、G3-009、G3-010、G4-022（分项） | G1-016（汇总） | 分项为主记录；G1-016 为其总括记录，框选次栏部分以 G4-001 为主 |
| 悬浮工具栏按视图/页面显隐与启用条件 | G4-023、G4-025、G4-005、G5-002（分项） | G1-017（总括） | 分项为主记录；G1-017 为总括记录，修完各分项即可关闭 |
| 悬浮工具栏按钮尺寸/样式/顺序 | G1-018（顺序/分组）、G4-006、G4-024（按钮样式） | — | G1-018 管顺序与分组；G4-006/G4-024 分别管框选/裁剪按钮与切片预设按钮的尺寸、样式、tooltip |
| 局部增强全局锁语义与显示对象卡锁定入口 | G4-015 | G3-013（锁语义部分；色带复制/粘贴归属为 G3-013 独有） | G4-015 主记录全局锁语义；G3-013 还需恢复色带复制/粘贴入口 |
| 刷新调度/重复渲染（插件侧） | G3-029、G3-017 | G6-060 | 公共刷新调度与 3D 渲染去重以 G3 为主；G6-060 为 flat_band 插件侧额外刷新，修复时并入刷新调度 |
| 定标/导出/更新等测试固化断言 | 见第五节 | 见第五节 | 测试修订与对应功能项同批验收 |

## 五、现版测试中固化的退化断言

修订原则：用 1.x 行为建立正例、保留 2.0 相应增强作为显式反例/独立选项（如「作为新数据源打开」），不要把退化继续写成预期。以下 file:line 来自 G5 表、G2 未核实第 3 条与 G6 记录；未运行这些测试，行号沿用分片。

| 现版测试（file:line） | 固化内容 | 1.x 反证（file:line） | 建议替换/补充断言 |
| --- | --- | --- | --- |
| tests/builtin/test_data_ui.py:291-303、:335（test_axis_assignment_dialog_has_no_calibration_buttons、test_axis_assignment_full_chain...） | 断言轴分配对话框没有定标按钮/属性/信号 | ui/axis_assignment_dialog.py:176-191；tests/integration/test_momentum_calibration.py:136-150；tests/integration/test_energy_calibration.py:156-175 | 改为断言存在「Kx / Ky 定标」「能量定标」两个 QPushButton（文字/顺序/tooltip）及 calibration_requested/energy_calibration_requested 信号；触发后被打开定标对话框且取消不改工作区 |
| tests/builtin/test_calibration_plugin.py:252-315、:317-360（另 :633-660 的 calibration_applied 写回路径） | 把定标默认「派生新源并保留原源」写成预期 | app/source_workspace.py:985-1055；tests/integration/test_momentum_calibration.py:172-222；tests/integration/test_energy_calibration.py:230-281 | 默认路径改为断言 active source_id 与页面 id 不变、坐标/区间/裁剪/选区按新定标重映射；派生新源测试保留为 as_new_source=True 的显式选项 |
| tests/builtin/test_spectral_analysis_plugin.py:744-767（test_second_derivative_matches_pure_algorithm_and_rejects_3d） | 断言 3D 主页创建二阶导失败且 code == invalid_params | app/refactored_app.py:9143-9168、6536-6582；tests/integration/test_second_derivative.py:76-177 | 改为断言 3D 主页弹出 X/Y/E 方向选择：取消不建页、选 X/Y/E 后按已知曲率数据生成正确 2D 切片/3D 结果；2D 路径保留原断言 |
| tests/builtin/test_updates_controller.py:391-406（test_offline_automatic_check_fails_silently） | 断言自动检查失败不调用 _show_message、无 warning 状态 | updates/update_controller.py:394-412；tests/updates/test_update_auto_check.py:75-147 | 断言自动失败显示警告（含代理/VPN 提示与「三天内不再提示」）并记录检查时间；免打扰 3 天内静默但 12h 检查继续；手动失败始终提示 |
| tests/builtin/test_display_controls_plugin.py:387-390（test_export_payload_rejects_unsupported_format，结合 home_page.py:460 export_formats=()） | 主页恒拒绝导出并当作预期 | app/refactored_app.py:10492-10525、10997-11065；tests/integration/test_export_payloads.py:20-40 | 改为断言主页可导出 MAT/NPZ（sample 含裁剪与全部时间帧，带 kx/ky/E/time）；仅真正不支持的格式/页型返回 unsupported_format |
| tests/builtin/test_export_publication_plugin.py:172-220（test_capture_publication_snapshot_builds_1d_2d_3d） | 只断言形状/轴标题；默认相机、空 delay、view_recipe=None、recipe_error=missing scientific state 未被质疑 | exporting/publication_export.py:174-305、371-570 | 断言快照冻结当前页真实相机/显示样式/时间区间/裁剪/轴标题/增强/render_quality，且 view_recipe 含目标页及祖先与 publication 草稿 |
| tests/builtin/test_export_publication_recipe_export_ui.py:57-78 | 只测取消勾选复现文件的单图导出，无真实勾选成功路径 | exporting/recipe_export.py:18-78；tests/integration/test_recipe_export.py:32-67；publication_dialog.py:2009-2055 | 补默认勾选导出：png 与 png.bsview.json 成对存在，JSON publication/style/output 与对话框一致、pages 仅目标链；第二文件写入失败回滚；重开复现恢复相机/显示 |
| tests/builtin/test_spectral_analysis_plugin.py:329-332 | 断言 slot 锚点（anchor:ctx.analysis_submenu/anchor:ctx.curve_ops）为平铺动作 factory，未约束「处理分析」子菜单与可见条件 | app/refactored_app.py:9601-9626；tests/integration/test_integration_context_menu.py:153-331 | 改为断言真实贡献装配：可用时出现「处理分析」QMenu 子菜单及顺序（能级态密度→EDC瀑布图→二阶导），无可用动作时整个子菜单隐藏；曲线操作仅在 1D/1d_comparison 页出现 |
| tests/builtin/test_shell_slots.py:806-893 | 用合成 QMenu(处理分析) 验证子菜单装配，未覆盖真实 spectral 动作返回 QAction 的平铺现状 | app/refactored_app.py:9601-9626 | 改为用真实插件贡献构建画布右键菜单并断言子菜单层级、空时不显示、DOS/1D 结果页不沿用来源页分析项 |
| tests/builtin/test_spectral_analysis_plugin.py:603-632 | 切片积分只测「静态 3D 拒绝」，未测单帧拒绝与 2D 无选区拒绝，固化当前不完整行为 | tests/integration/test_selection_slice_dos.py:168-189、301-325 | 补断言：4D 单帧（shape[...,1]）拒绝、2D 轴积分页无有效选区拒绝（提示「有效框选范围」）、有正确选区按选区/正常区间积分；同时锁定 T 入口在 ≤1 扫描帧时禁用 |
| tests/builtin/test_spectral_analysis_plugin.py:431-441 | EDC 无选区拒绝 | processing/edc_operation.py:809-831 | **与旧版一致，不是退化，保留即可**（G5-008）；不要按「3D 无框取整图」修改 EDC |
| tests/builtin/test_export.py:515-520 | 断言格式菜单文本等于 [导出为 NPZ…]，锁定「顶栏/悬浮导出 = 格式菜单」的 2.0 结构 | app/refactored_app.py:923-955、10997-11065、1144-1153 | 改为断言顶栏导出打开出版图窗口、悬浮「导出结果」按页型导出当前结果数据（默认名/过滤器/内容），图片格式菜单不再占据这两个入口 |

补充（非固化退化断言但需同步修订/新增或待决策）：

- tests/builtin/test_shell_slots.py:156 断言窗口标题为简化标题；若 G1-036 决策恢复「BandScope vX.Y.Z」需同步修改。
- G6-009、G6-012、G6-029 等需新增或修订用例（运行中锁定工作模式、暂停/继续按钮、并行会话后台推进），分片 G6 未核实第 11 条已注明。
- G4-016/G4-017 引用的 tests/builtin/test_local_enhancement_gaps.py:523-702 需按 G4-015/016/017 恢复后的菜单项与锁定语义核对；G4 分片未将其列为退化断言，修订前先复跑确认。
- G1-029/G1-036/G2-009/G2-021/G2-023/G4-015/G4-018/G4-020/G6-016/G6-026/G6-085 等含「需决策」分支，测试断言随决策结果同步。

## 六、必须保留的 2.0 新增能力

以下为分片判定「有意保留的增强」（24 项），以及 2 项「已一致（有意保留的增强）」（计入总览「已一致」但同样受保护）。恢复旧形态时不得砍掉这些能力；如需改变入口形态，保持功能等价并在验收记录说明对旧流程的影响。

| 编号 | 能力 | 保留理由与对旧流程的影响 |
| --- | --- | --- |
| G1-037 | 2.0 新增能力（有意保留的增强） | 增强；注意空槽绑定已打开页面会违反「同页单视图」不变量（见 G1-029），以及空槽进入「仅 active view 有页面」的 1D 工具条/当前页语义需一并验证。 |
| G2-004 | MAT 文件改为私有临时转换 | 增强；若后续导出/配方需要原始 MAT 路径，已保存 file_path= 原 .mat、display_name 用 stem，可读回原文件。 |
| G2-033 | 缺失插件占位页、无损回写、禁止导出与插件恢复重挂（已一致，含 2.0 增强） | 注意与 G2-028 配合时占位页原始载荷须继续逐字节保留（不要把新加的 view_state/recipes 强制写入占位页）。 |
| G2-037 | 后台计算服务：线程池执行、取消令牌、代次失效、资源预算与所有者封口 | 无需改动。 |
| G2-040 | 计算后端偏好迁移到插件设置存储 | 增强；如需兼容旧用户可在首次启动读取旧 QSettings 键作为回退（可选项）。 |
| G3-025 | 旋转与相机/翻转等 3D 状态在 1.x 的「视图级」语义在 2.0 合并到页面参数 | 增强，但明确「视图态（相机/缩放/工具）↔ 页面参数（显示/旋转/翻转/区间）」归属与同步时机，避免内存态与参数不一致。 |
| G3-035 | 显示目标协议与外部目标同步（2.0 新增） | 增强；在 G3-013 对齐后按 1.x 测试 test_local_enhancement_controls.py/test_multi_region_interaction.py 校验目标切换与锁。 |
| G4-019 |  | 增强。需注意 toggle_lock 跟随 2.0 单区锁定语义（与 G4-015 一并修正为与 UI 一致），并补测试防止 Agent 与 UI 状态漂移；对旧流程无破坏（仅新增入口）。 |
| G4-028 |  | 增强（路径页展示来源体位置有助于定位），需在验收记录中说明对旧流程的影响（路径页多出定位器缩略图）；若影响布局或性能需评估。 |
| G5-019 | 粘贴曲线的横轴匹配策略差异（per_curve 跳过校验） | 增强，但补一条说明/测试：仅 per_curve 允许不同横轴，shared 仍严格校验；并确认粘贴进 per_curve 页的导出/绘图不丢曲线。 |
| G6-030 | 会话右键菜单/头部入口的演进（保留项） | 2.0 统一设置页（减少重复窗口），但建议在对话窗口恢复齿轮快捷入口并直接定位到 Agent 页，避免旧流程多步跳转；对旧流程影响：入口层级增加一步，不丢功能。 |
| G6-031 | 外部 MCP 控制移入对话窗常驻行 | 该快捷入口，但按 G6-001 布局恢复时改为可折叠/次级区域，避免常驻占用垂直空间；对旧流程影响：入口从设置页移到对话窗，功能等价且更短。 |
| G6-032 | 按会话保存输入草稿 | 切会话/切页与关闭重开后草稿应一致，发送成功清空对应草稿。 |
| G6-033 | 会话目标绑定与并发冲突处理 | 修复 G6-029 后验证 A 运行中工具落到甲、B 抢改同一对象时出现冲突卡且选择/授权仍生效。 |
| G6-034 | 中断恢复差异卡与工程续作 | 差异与重试逻辑不得在改回旧布局时丢失。 |
| G6-035 | 未读标记与并行会话列表 | 未读机制；按 G6-008 调整列表标记显示以区分 v1「未完成」圆点；取消/删除/已读操作需与并行会话联动。 |
| G6-036 | 窗口几何记忆与最小化收起 | 恢复三栏布局后确保最小尺寸与几何恢复不冲突。 |
| G6-037 | 运行中补充指令排队（2.0 新增交互） | 排队能力，但应在对话流显示「待处理」状态且避免按钮禁用与回车行为不一致造成困惑（恢复发送/停止切换按钮时明确 Enter 在运行中的语义）。 |
| G6-041 | 提供商/模型下拉拆分与刷新服务 | 拆分与刷新按钮（解决 v1 分组下拉在外部配置变化后不能即时刷新）；对旧流程影响：多一步切换服务，但操作可见性更好。 |
| G6-047 | 手动「已是最新版本」改为非模态状态/Toast | 非模态（不打断操作且满足「窗口保留」）；需确认状态行与 Toast 不会同时重复打扰（当前仅一次 Toast）。 |
| G6-052 | 升级影响评估与版本兼容提示增强 | 版本兼容提示与升级影响评估是 2.0 有价值新增，修复 G6-042/043/045 时不要回退这些保护。对旧流程影响：旧目录缓存会被安全忽略而显示「无法确认」，比误报暂停更准确。 |
| G6-064 | 2.0 新增 Agent 工具与 shell 命令入口 | 需注意命令入口绕过面板会直接写全局状态（见 G6-059），修复按页状态后命令应作用于当前页且带来源校验（args 可传 page_id）。 |
| G6-072 | 2.0 新增 Agent 工具与命令入口 | 修复 G6-066 后命令与卡片并发安全；analyze 工具参数应校验 axis 枚举（已有 schema + run_analysis 校验）。 |
| G6-081 | 瀑布页导出回读与自定义页型（2.0 新增能力） | 自定义页型与导出能力；补旧 plugin_derived 瀑布页打开/迁移的兼容或明确不支持提示；页内按钮与读回数值需在 G6-080 修复后一致。 |
| G6-082 | 设置页、Agent 工具与命令入口（2.0 新增） | 结合 G6-076 让命令/Agent 工具走同一严格校验，结合 G6-077 补齐保存默认值/应用到当前页语义。 |
| G6-093 | 2.0 新增 Agent 工具与设置页入口 | 结合 G6-085 明确设置持久化/保存按钮语义，结合 G6-086 避免 restore_state 被页面参数污染。 |

分片对保留项的共同约束（摘自 G6「必须保留的 2.0 新增能力清单」与各组处理建议）：

- Agent：并行会话与未读（G6-035）、会话目标绑定与冲突协调（G6-033）、中断恢复差异卡（G6-034）、按会话草稿（G6-032）、三档授权统一管理、模型服务/刷新服务拆分（G6-041）、外部 MCP 快捷控制（G6-031）、窗口几何记忆与最小化收起（G6-036）、流式 Markdown/推理折叠/交互卡片、运行中补充指令排队（G6-037）、流式续写/校验回喂/回滚/自测（现有 test_agent_stream_recovery.py 等）；修复 G6-029 后并行会话才能兑现「A 后台继续、结果归 A、B 保焦点」。
- 更新：非模态「已是最新版本」状态/Toast（G6-047）、版本兼容提示与升级影响评估（G6-052）、统一设置页（G6-053）、12h 周期与安全下载/校验/启动及冒烟守卫（G6-050/055）。
- 外部插件：flat_band_opacity 的 v2 清单/3D 限定/volume_display_hooks/页面参数/预设/命令与 Agent 工具（G6-064）；integral_demo 的后台计算与 _TaskBridge 投递/代次校验/父页冻结/命令（G6-072）；edc_waterfall 自定义 waterfall 页型/配方与 npz/json 导出回读/页内偏移按钮/统一设置页/命令（G6-081、G6-082）；voxel_swarm_intro 声明式叠加层/自持时钟/停用与热重载清理/Agent 工具与设置页（G6-093）。
- 工作区/数据/显示：空视图槽与 duplicate_page、RecoveryBanner、插件管理与核心服务提供者页（G1-037）；MAT 私有临时转换（G2-004）；后台计算服务（G2-037）；计算后端偏好迁移到插件设置存储（G2-040）；缺失插件占位页/无损回写/禁止导出/恢复重挂（G2-033）；3D 状态合并到页面参数（G3-025）；显示目标协议与外部目标同步（G3-035）；局部增强 Agent 工具（G4-019）；路径页切片定位器（G4-028）；粘贴曲线 per_curve 横轴策略（G5-019）。

## 七、未核实与外部依赖

共 12 项分类为「未核实」（G1-038、G2-042、G3-012、G3-023、G3-026、G3-034、G4-013、G5-031、G5-032、G6-020、G6-089、G6-091），另有各分片「未能核实的项」中的运行态与外部依赖。按「需要什么证据才能定论」分组如下：

### 7.1 需要原生窗口/实窗截图与交互证据（WSe2_step.npz、Windows 原生窗口）

| 编号/来源 | 未核实内容 | 定论所需证据 |
| --- | --- | --- |
| G1-038 | 浮窗透明圆角/抗锯齿/阴影与 VTK 原生窗口叠放、多屏/DPI、RotationDialPanel z-order、ToolTipWindow(siui) 导入、主题切换 3 次遍历时延、第 7 视图/空槽手感 | 原生 Windows 窗口截图与点击/时延记录；离屏跑 tests/builtin 与 tests/integration 相关段 |
| G3-012 | 轴标题控制器与 2D/3D 标题编辑入口可见性/行为 | 对照 1.x test_axis_title_integration.py 的 2.0 集成测试；实窗右键 3D 标题核对 |
| G3-023 | 轴区间条仅 2D 可见；3D 主页单层切片/区间控件是否缺失 | 构造主页 3D slice_info/轴积分页断言底栏控件；对照 test_axis_interval_pages.py |
| G3-026 | 切片定位器迁移到每视图宿主后的节流、折叠、页隔离与销毁 | 对照 test_slice_locator_pages.py；实窗拖动/滚轮与缩略图刷新延迟 |
| G3-034 | 2 分量体积通道在非 GPU mapper / 大数组下的可见性（alpha 写回、mask、状态切换） | 修复 G3-002 后实窗像素检查；requires_opengl 2 分量大体积渲染；单元测试检查 channel.buffer |
| G4-013 | 去噪会话/工程恢复后是否应自动重算（restore_state 置 idle 不提交） | 合成数据添加 Gaussian 等到 applied 后保存/重开，断言 state/committed；确认 1.x 工程重开预期 |
| G6-020 | 窄窗口（620×640、640×680、800×600）输入区可用性 | 原生窗口多尺寸截图；断言发送/输入/＋在窗内 |
| G6-089 | 关闭视图后的动画清理 | 原生窗口或带真实 overlay service 的集成：播放中关闭 3D 视图断言定时器停止、active_runs 为空 |
| G6-091 | 动画期间界面控件响应（输入→反馈时延） | 原生 3D 播入场/迁移同时拖动滑块/切页，记录时延分布 |
| 各组视觉细节 | G4 去噪 CardGroup 折叠/局部增强卡片间距/裁剪框选 34×30 vs 28×26；G6 Agent 三栏/控件尺寸/工具面板动画；G3 工具栏顺序与浮窗 | 原生窗口同尺寸同缩放同主题截图对照 v1.28.0；离屏断言控件树/尺寸 |

### 7.2 需要真实外部程序、网络或凭据

| 编号/来源 | 未核实内容 | 定论所需证据 |
| --- | --- | --- |
| G5-031 | Blender 工程/批量导出（真实 .blend 与外部软件） | 假 Blender 可执行文件跑 test_export_blender_export/batch；安装真实 Blender 后导出回读 |
| G5-032 | Illustrator (.ai) 导出与外部程序调用 | 安装/不安装 Illustrator 两种环境运行 output-options 测试并真实导出 .ai |
| G6 未核实 1–3 | Agent 真实 LLM 调用、流式续写、工具回执、权限确认、凭据管理器、三栏视觉与并行会话实窗 | 真实/假 transport 离屏 + 原生窗口 1180×760、640×680 截图；不发起收费调用 |
| G6 未核实 4–5 | 更新真实链路（GitHub/MatElab 检查、登录、目录拉取与验签、Authenticode、安装器启动、代理提示、升级影响真实目录） | 联网但隔离的设置下用测试源/签名夹具验证；正式发布链路按 docs/development/releasing.md 验收 |

### 7.3 需要外部插件真实运行/安装包与热重载链路

| 编号/来源 | 未核实内容 | 定论所需证据 |
| --- | --- | --- |
| G6 未核实 6–10 | flat_band 真实 3D 显示与串页/时延/导出数值；integral_demo 后台计算/竞态复现；edc_waterfall 原生绘制与菜单显隐；voxel_swarm 实窗动画与热重载清理；四插件启用/试用/禁用/卸载/热重载与旧包迁移；安装包/插件包构建签名 | 插件管理 UI 实窗操作 + 隔离安装启动检查；假 transport/假时钟复现竞态；原生 3D 截图与数值回读；CI 产物签名/目录校验 |

### 7.4 需要运行自动化测试与确认未提交改动

| 编号/来源 | 未核实内容 | 定论所需证据 |
| --- | --- | --- |
| 各组「未能核实的项」 | 按 Phase 1 约束未运行任何 unittest/compileall/架构守护/实窗脚本；所有「已一致」为静态对照；未提交改动是否破坏现有 tests/builtin、tests/integration（含 test_shell_slots.py:156 标题断言、test_workspace_view_grid 槽位布局假设）未验证 | 在隔离环境运行严格模式架构守护与分目录回归；先跑 tests/builtin、tests/integration 再进入阶段 2 |
| G2-042 | 切源后相机/控件/选区/插件默认状态隔离（2.0 多视图架构） | 迁移 test_source_workspaces.py:166-603 到 2.0 离屏集成：双源交替切换并断言状态互不串用 |

### 7.5 需要旧版细节/跨插件链路核对

| 编号/来源 | 未核实内容 | 定论所需证据 |
| --- | --- | --- |
| G2 未核实 1/2/5 | 画布右键定标项真实可见性、自动建页边界、定标派生后页面树表现、去噪变换命中条件、出版图 1D/2D 分支 view_recipe 赋值；1.x 部分辅助与测试未逐行读；定标对话框与 1.x 控件级对照未完成 | 逐行读完 canvas/service.py 与 publication_export 私有方法；比对 1.x momentum/energy_calibration_dialog |
| G4 未核实 | 切源/切页去噪取消时机语义；3D 裁剪首帧相机是否经其他路径继承；局部增强逐位数值等效（ensure_display_state 无调用者）；home_slice_info 与画布 view_kind；切片区间/路径导出字段名与数值 | 原生窗口/合成数据逐位比对；与产品确认取消语义；逐键核对导出 NPZ |
| G5 未核实 | 数据层时间区间映射（Energy-DOS 对任意 capture_view_data 是否按页面时间区间）；2D 切片积分未运行；旧导出对话框与快照跨页切换时序；export/direct.py 与生产路径等价性 | 合成/真实数据跑 Energy-DOS 时间积分与 2D 选区积分；多视图切焦点时序测试；修复后以真实 UI 路径验证 |
| G6-060 相关 | flat_band 无插件 vs 有插件时拖动/滚轮时延与重复绘制开销仅静态推断 | 计数 stub canvas 与性能采样 |

## 八、P0 阻断项

以下缺陷直接阻断「测量或使用」应用本体，应优先于阶段 2 的性能测量与阶段 3 的逐项恢复处理。

### P0-1 3D 视图在真实窗口的视图格中不可见 —— **未证实，证据受窗口遮挡污染**

- **现象与证据**：三份抓取（`window.grab()`、Win32 `PrintWindow(PW_RENDERFULLCONTENT)`、窗口自身 DC 的 `BitBlt`）在当前工作区与干净 HEAD 副本上都显示视图格内只有空态提示「从左侧页面树或分组拖入页面以创建视图」、没有体积，路径为 `.local/outputs/parity/diag3d-main/printwindow.png`、`.local/iso/head-clean/.local/outputs/parity/diag3d-headclean/printwindow.png`、`.local/outputs/parity/diagwindc-main/windc_plotter.png`。
- **为什么这些证据不能成立**：本次全部抓取都在 BandScope 被用户另一个全屏应用遮挡的状态下进行（桌面区域抓取 `.local/outputs/parity/diagscreen-main/desktop_canvas_view_host.png` 直接抓到的是那个应用）。Windows 对完全被遮挡的窗口停止重绘，三种抓取因此都只能拿到陈旧画面——连 VTK 互操作器自己的窗口 DC 里都显示着父级网格的文字，而不是它自己的渲染结果。与此同时 `.local/outputs/parity/diagwin-main/diag_native_windows.json` 显示 `main_window` / `view_grid` / `view_cell_body` / `canvas_view_host` / `canvas_3d_view` / `plotter` 六层窗口的 `GetWindowRect` 与 `IsWindowVisible` 全部正确（3D 视图位于屏幕 249,136、1940×1117，全部可见且父子关系正确），`canvas.capture_view_snapshot` 数值正确且无 `render_error`。
- **已确证的部分（与遮挡无关）**：干净 HEAD 的 VTK 渲染缓冲里体积确实不可见——首帧未 `reset_camera`，相机停在 VTK 默认等轴位置而数据盒归一化到 0..200 世界坐标（`.local/iso/head-clean/.local/outputs/parity/diag3d-headclean/plotter.png` 只有坐标线框与 0–61 色标）。工作区未提交改动已在 `surfaces.py` 首帧无 `camera_pose` 分支加入 `reset_camera()` + 默认朝向（`.local/outputs/parity/diag3d-main/plotter.png` 中体积已正确取景），但该改动未经验证（见 G3-002）。
- **结论与后续**：**不得**据上述截图把「视图格内看不见体积」立项为缺陷；正式判定必须在 BandScope 处于前台时复测（已向维护者询问测量窗口）。复测时若仍不可见，再按 G3-003（`ResetCameraClippingRange` 缺失、`_camera_initialized` 不随换页/换源/裁剪复位、`VolumeRenderSession` 恢复 `saved_camera` 带入新包围盒）与 G3-034（2 分量 alpha 通道写回 / `reshape` 视图 / FixedPoint mapper 支持）排查。

### P0-2 出版图「同时保存复现文件」默认路径必失败

- **现象**：出版图对话框默认勾选「同时保存复现文件」并调用成对导出，当前快照 view_recipe=None、recipe_error="missing scientific state"，export_pair 抛 RecipeError 中止导出；用户按默认操作无法写出图片+复现文件。
- **证据路径**：分片记录 G2-034、G5-028、G5-030（无独立截图/日志）；旧版对照 exporting/publication_export.py:289、recipe_export.py:18-78、publication_dialog.py:2009-2055、2192-2255；2.0 定位 builtin/export/service.py:455-570（:568 固定 view_recipe=None）与 builtin/export/publication_dialog.py:2192-2255、recipe_export.py:18-78。
- **当前根因状态**：源码定位明确，未运行 UI 复现。修复需由持久化/导出协作从同一时刻快照冻结目标页及祖先、相机/显示/区间/标题/环境/处理链/结果/出版草稿（G2-028、G2-030、G5-028、G5-029、G5-030），写出旁车并支持重开；在恢复顶栏「导出」入口（G5-022）时一并保证图像与复现文件成对写出、失败回滚与切页后重新冻结。

其它高优先级但不列为 P0（影响局部流程而非整应用测量）：G2-013（作为新数据源打开未登记工作区）、G2-015/G2-016（定标入口链断、定标语义改派生新源）、G2-024（绘制比例提交后不刷新）、G2-028/G2-030（Schema 8 冻结内容与载入流程）、G5-022（顶栏导出/出版图无生产入口）。

