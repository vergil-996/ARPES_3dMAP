# 当前计划

本索引只列尚待设计或实施的工作；按任务选择对应计划，不批量读取本目录。

- [精简 BandScope Agent 的 Harness](agent-harness-simplification.md)（2026-12-23 · 已实施并随 v2.0.7 发布；本机全量回归 3,371 项、严格架构守护 53 项与工具目录审查通过，真实模型复测与桌面人工视觉验收未执行）
- [BandScope 插件扩展能力改进计划](plugin-extensibility.md) · [六阶段实施任务与验收](plugin-extensibility.md#bandscope-六阶段实施任务与验收) · [15 个随附插件审计与仓库实施入口](bundled-plugin-extensibility-audit.md)（已实施并随 v2.0.7 发布；真实窗口与人工视觉验收待执行）
- [BandScope 二维切片悬浮定标工具](slice-calibration-tool.md)（已随 v2.0.5 发布；原生窗口人工视觉验收待执行）
- [路径切片结果页与 1D 曲线结果页的定标、裁剪与框选](path-and-1d-calibration-tools.md)（1D 能量横轴三线定标与路径页验收状态见主记录）
- [BandScope 通用 Harness 改进计划](agent-harness.md)（已随 v2.0.5 发布；真实模型复测与桌面窗口人工验收待执行）
- [BandScope Agent 通用 Harness 第二轮改进计划](agent-harness-followup.md)（已随 v2.0.5 发布；首轮复测后的操作范围、受阻恢复与验收纠错；真实模型复测与人工验收待执行）
- [独立官方插件发版](independent-plugin-releases.md)（2.0 首发后规划）
- [BandScope 1.x 业务功能与交互恢复计划](full-pluginization-parity.md)（以 v1.28.0 为基准，附[逐插件清单](full-pluginization-parity-plugins.md)和[跨插件验收流程](full-pluginization-parity-validation.md)）
- [BandScope 2.0 全面插件化架构改造与实施总计划](full-pluginization.md)（2026-12-16 · 实施中：Gate 0 与 Wave 0–4 已合入，Wave 5 进行中；微内核 + 2.0 统一服务与扩展点协议 + 15 个随附插件 + 全部核心服务显式可替换与崩溃回退 + 2D/3D 原图交互与自定义交互页 + 两级空白视图 + 离屏子进程 GUI/交互自测 + 4 个官方插件 2.0 重写；配套[契约规范](full-pluginization-contracts.md)、[全量核销矩阵](full-pluginization-inventory.md)与[多 Agent 任务书](full-pluginization-workstreams.md)；197 个源码模块的核销状态见[核销台账](full-pluginization-writeoff.md)）
- [BandScope Agent 第一阶段实施计划](agent-project-editing-and-retry.md)（已随 v2.0.3 发布；全目录回归通过，真实模型对照评估待执行）
- [BandScope Agent 第二阶段实施计划](agent-analysis-evidence-and-plugin-checks.md)（已随 v2.0.3 发布；实测效果对照与冻结包验收待执行）
- [BandScope Agent 第三阶段实施计划](agent-model-capabilities-and-gateways.md)（已随 v2.0.3 发布；真实服务联调与人工视觉验收待执行）
- [BandScope Agent 第四阶段实施计划](agent-coordination-and-readonly-batches.md)（已随 v2.0.3 发布；真实联调与人工/冻结验收待执行）
- [BandScope Agent 通用交互与任务恢复优化计划](agent-interaction-and-recovery.md)（已随 v2.0.3 发布；真实模型盲测与人工验收未执行）
- [BandScope 助手并行会话与插件制作实施计划](agent-parallel-sessions.md)（实施中：阶段 1、5 宿主侧、6 盘点已有代码与记录，阶段 2 实施中，状态见计划内「实施记录」）
- [BandScope Agent 总体实施计划](agent-dual-mode.md)（已实施，已随 v1.28.0 发布 GitHub 与 MatElab（2026-12-15）；双模式、Skill、主动澄清、目标执行、热切换授权、标准插件 API 6 与一次性计算；真实模型案例未全部通过，独立安装环境与人工视觉验收未执行，状态见主记录）
- ~~[Agent 原路线图](agent-roadmap.md)~~ · ~~[产品与架构设计](../architecture/agent-integration.md)~~（历史记录；产品、授权和工具范围以当前主记录为准）
- ~~[上一版插件制作计划](agent-plugin-creation.md)~~（已由 [BandScope Agent 总体实施计划](agent-dual-mode.md) 取代，仅作历史记录；原实现与验收记录 [1](agent-plugin-creation-stage1.md)、[2](agent-plugin-creation-stage2.md)、[2C](agent-plugin-creation-stage2c.md)、[3](agent-plugin-creation-stage3.md)、[4](agent-plugin-creation-stage4.md)、[5](agent-plugin-creation-stage5.md)、[6](agent-plugin-creation-stage6.md) 保留追溯；个人插件库、草稿／合成测试授权与旧制作流程已下线）
- [BandScope Agent 通用分析能力优化实施计划](agent-general-analysis.md)（2026-12-19 · 阶段 0–3 已实施并随 v2.0.2 发布，离线回归、严格架构守护与工具目录审查通过；真实模型盲测、人工视觉与冻结包验收待执行）
- [Agent 通用科研分析优化计划](agent-scientific-analysis.md)（模型识图、[工具调用失败后的恢复](agent-scientific-analysis.md#p0-工具调用失败后的恢复)、只读探索、选区验证、一次性科研编程）
- [Agent 会话导出（内部测试反馈用）](agent-session-export.md)（已实施（2026-12-13），改动未提交；会话右键菜单加「导出…」，导出所选会话的脱敏压缩包；条目补时间与轮次、每轮元数据、通知错误码；定向回归 179 项通过，真实窗口导出与人工检查未执行，状态见主记录）
- [BandScope 解耦总计划](decoupling-roadmap.md)（A–E 五个方向及后续子计划入口）
- [方向 A · 数据源与页面状态恢复](source-page-state.md)
- [方向 B · 视图切换与刷新](view-switching-and-refresh.md)（已实施（2026-12-11），改动未提交；`activate_page` / `activate_view` 统一四步切换时序、同视图切页自动退出裁剪/框选工具、`RefreshTarget` 与协调器按视图/源取消、晚到缓存写入/失败回调/增强异步通道收口、批量重渲染中止；定向与全量回归通过，真实窗口验收未执行，状态见主记录）
- [方向 C · 分析操作与主窗口（首期：选区 EDC）](analysis-operations-and-edc.md)（已实施（2026-12-11），改动未提交；抽离零 Qt 的选区 EDC 纯计算与结果/错误契约、建立支持指定 `source_id`/`page_id` 与可控 `register`/`activate` 的统一分析入口、支持同源非当前页与非活动数据源只读准备并按归属登记结果页、桌面入口瘦身为薄适配层；定向、相邻与全量回归通过，真实窗口脚本 57/58（唯一失败项为 6 视图上限导致的等待超时，改动前后一致），实窗双源验收与人工视觉复核未执行，状态见主记录）
- [方向 D · 结果页的显示与导出（首期：1D 曲线结果页）](result-display-and-export.md)（已实施（2026-12-11），改动未提交；建立零 Qt 的 `Result1DModel` 与纯表格写出模块，统一画面、出版图与数据文件在坐标标签、E 轴翻转、ROI 范围、裁剪／裁空、对数页数值上的口径，并提供多源无弹窗定向导出入口；新增单测 34 项、三路一致性 14 项、定向导出 6 项，全量回归 3507 项通过，真实数据验收通过，验收记录与未执行项见主记录）
- [方向 E · 插件宿主与生命周期](plugin-instance-lifecycle.md)（已实施（2026-12-11），改动未提交；宿主内部入口 `replace_instance` 安全替换同 ID 的单个插件实例：封口与失效边界、只等目标任务、按所有者释放、恰好一次 `release()`、失败与重试；定向与按包全量回归通过（14 项失败均在 HEAD 复现），真实窗口验收 37 项通过、1 项未执行（观察者计数），三维画面另用画布截图核对，状态见主记录）
- [裁剪工具与框选工具解耦重构及多次裁剪聚焦修复](crop-and-selection-decoupling.md)（已实施并验收，已随 v1.26.1 发布 GitHub 与 MatElab（2026-12-11）；裁剪与裁空合并为单盒无编号裁剪工具、与框选彻底解耦并严格互斥，框选改为左键呼出、按页独立编号池且删后回收、支持区域改名读写框；同时修复多次裁剪／裁空聚焦已有结果页与切视图状态时序；定向 307 项、全量 3372 项与 16 个实窗脚本通过，人工视觉复核、150% DPI 与冻结包验收未执行，状态见主记录）
- [悬浮工具栏顶层透明浮窗化与 2D Matplotlib 画布分数 DPI 重绘修复](canvas-toolbar-floating-window-and-2d-canvas.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；工具条与框选次级栏改为 `Qt.Tool | Qt.FramelessWindowHint` + `WA_TranslucentBackground` 顶层透明浮窗并用 `windowOpacity` 淡入淡出，新增 `BandScopeFigureCanvas` 修掉分数 DPI 局部重绘白线，开启 `AA_DontCreateNativeWidgetSiblings`，`ViewGrid` 放行 `Qt.Tool`、聚焦描边改由单元格绘制；定向与全量回归、WSe₂ 真实窗口验收（像素比 1.5625 与 1.25）通过；维护者人工视觉复核、150% 独立 DPI 实跑与冻结包验收未执行，状态见主记录）
- [绘制比例：三维与二维绘图的轴比例基准](drawing-ratio.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；三轴世界长度由坐标来源与单位推导，用户可在轴分配窗口手动拉伸并统一驱动三维、二维、切片定位小图、出版图与 Blender；自动化与 WSe₂ 真实数据脚本通过，实测该数据缺单位元数据故命中立方体分支；人工视觉复核与冻结包验收未执行，状态见主记录）
- [多视图网格：拖入建视图 / 关视图不删页 / 点选控制 / 拖动交换](multi-view-grid.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；右侧两行网格最多 6 个视图，拖入页面新增视图、× 只关视图不删页、点选切换控制对象、拖动标题条交换位置；第二期已实施：每个视图独立实时渲染，点击只切换受控对象、没有任何画布移动；拖拽带虚化跟随体、昼夜主题全局生效；自动化新增 65 项、全量回归 2915 项通过、WSe₂ 真实窗口验收 57 项通过；页面树真实拖拽手势与人工复核未执行，状态见主记录）
- [多视图聚焦、隔离与结果页开新视图](multi-view-focus-isolation.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；交互对象按视图持有、工具条可拖动且只在聚焦视图显示、点击任意位置聚焦、状态灯与整格描边、新建结果页开新视图并在满 6 个时报错提示、空缺位占位框；验证状态见主记录）
- [视图圆角：二维画布裁剪与三维画布描边浮窗](view-rounded-corners.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；二维画布与快照按圆角裁剪、空白页四角留空，三维原生画布由输入透明的顶层描边浮窗盖住四角；定向 70 项通过；真实窗口 120 项通过（含三维视图四角的屏幕像素与系统层命中测试）、3 项失败来自另一处正在进行的「多视图放大」改动；发布前全量回归 3293 项通过，状态见主记录）
- [专注画布改为多视图放大](view-zoom-focus.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；专注画布不再隐藏分析与页面侧栏：单一视图下按钮收起，多视图下放大当前视图为唯一视图、再点一次回到多视图，放大时点左侧标签换视图、恢复后聚焦对应标签视图；验证状态见主记录）
- [2D 切片页左上角：数据体迷你体渲染 + 切片范围标记](slice-locator-overlay.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；轴积分切片页与单层切片页左上角叠加迷你体渲染与整块范围标记；2026-12-08 改版：拖拽与主 3D 视图同一套轨迹球手势（左键旋转可翻面、Ctrl+左键滚转、滚轮推拉，不提供平移），右下角图标收起、收起后左上角留展开按钮且不跨页；自动化 82 项（含与 VTK 逐步对比）、全量回归 3057 项与 WSe₂ 真实窗口验收 30 项通过；人工视觉复核与冻结包验收未执行，状态见主记录）
- ~~[插件沙箱通道与会话内热加载（阶段 0）](plugin-sandbox-hot-reload.md)~~（已由 [BandScope Agent 总体实施计划](agent-dual-mode.md) 取代；旧「开发中」页签与旧沙箱面板已下线，可信源码试用改由插件制作工程与试用管理提供）

- [体素蜂群多视图适配：底座隔离、双向切页过渡与双视图定向迁移](voxel-swarm-multiview-adaptation.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；按视图隔离叠加层与运行态、V2 继承 V1 观察朝向并居中缩放、裁剪/裁空开新视图统一走双视图“传送门”定向迁移 + V1 无粒子平滑长回、单视图与放大模式支持含兄弟裁剪页在内的双向差集过渡；真实窗口验收 55 项通过，人工视觉复核与归档待办）
- [体素蜂群过渡连续性：显示映射滑移 + 父页→子页退场](volume-swarm-transition-continuity.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；切换裁剪 / 裁空页与父页时整幅画面按上一页与新页的逐体素显示数组连续过渡，父页 → 子页同样播放退场；验证状态见主记录）
- [体素蜂群过渡：裁剪 / 裁空退场与切回来源页吸回](volume-swarm-transition.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；宿主新增 `volume_transition_overlay` 能力与五个过渡钩子，`api_version` 仍为 5；裁剪 / 裁空后被去掉的体素散出视野外，切回来源页时吸回并逐体素点亮；自动化与 WSe₂ 真实窗口验收 38 项通过，入场验收重跑 131 项通过；维护者人工视觉复核待办）

- [双端区间条：中点圆点的可编辑坐标浮框](center-handle-coordinate-popup.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；区间分离时的中点圆点获得可编辑的中心坐标浮框，悬停显示、输入即改、拖动跟随；自动化通过，真实窗口与人工视觉验收未执行）
- [插件参数设置：插件管理条目级入口](plugin-settings-entry.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；「已安装」列表条目末尾提供「设置」入口并弹出独立对话框，原「插件设置」页签删除；验证状态见主记录）
- [体素蜂群入场：参数设置移入插件管理设置入口](voxel-swarm-intro-plugin-settings.md)（已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；插件 1.3.0 声明 `plugin_settings`，参数唯一入口是条目末尾的「设置」；2026-12-08 起重播入口已移除，外观页不再有本插件的卡片；验证状态见主记录）
- [体素蜂群入场：粒子落位即点亮（逐体素揭示）](volume-swarm-intro-reveal.md)（已实施并随 v1.25.1 发布 GitHub 与 MatElab；宿主用逐体素 alpha 通道按粒子落位点亮真实体素，替换交接窗口的交叉淡入；协议升 api_version 5、粒子数默认 6 万上限 20 万；定向 194 项、全量 2635 项与 WSe₂ 真实窗口验收 43 项通过；维护者人工视觉复核待办）
- [体素蜂群入场：交接跳变修复](volume-swarm-intro-handoff.md)（已实施，未发布；宿主把真实体素的二值显现改为交接窗口内的交叉淡入，插件落位前保留少量速度；定向 132 项与全量 2569 项通过；该版本的真实窗口验收不再执行，已被上一条逐体素揭示替换）
- [体素蜂群入场（宿主能力 + 插件）](volume-swarm-intro.md)（已实施；协议、会话、插件、集成自动化与 WSe₂ 真实窗口验收 17 项通过，主程序版本号已与插件 `requires_app` 对齐到 1.24.0；已随 v1.24.0 发布 GitHub 与 MatElab（2026-12-04）；人工视觉复核结论：收尾跳变，修复见上一条）

- [2D 切片实时旋转与空间交互工具共存](live-slice-rotation-interactions.md)（已实施并随 v1.23.1、v1.23.2 发布 GitHub 与 MatElab；v1.23.2 全量回归 2406 项通过，WSe₂ 旋钮共存 41/41，轴切片 4/7（数值容差与 45° 精确帧等待超时待查）；人工验收待办）

- [Z 轴旋转后的裁剪、裁空与分析页](z-rotation-crop-analysis.md)（已实施并随 v1.23.1 发布 GitHub 与 MatElab；2380 项全量回归与 WSe₂ 实窗自动验收 63/63 通过；维护者人工视觉、鼠标手感与科研出图认可待验）
- [BandScope 按钮图标高 DPI 优化交接计划](fluent-icon-high-dpi.md)（已实施；2012 项全量回归、多倍率像素与单屏实窗验收通过；真实双屏跨屏移动待验；v1.22.4 已发布 GitHub 与 MatElab）
- [BandScope 自动轴分配与加载后重设](axis-assignment.md)（已实施；自动化与 WSe₂ 真实窗口验收通过；v1.22.1 已发布 GitHub 与 MatElab；2026-11-23 扫描滑块设置移入轴分配窗口，v1.22.5 已发布 GitHub 与 MatElab）
- [BandScope 画布工具栏与 Z 轴旋钮改造](canvas-toolbar-rotation-dial.md)（已实施；定向测试与 WSe₂ 真实窗口验收通过；v1.22.1 已发布 GitHub 与 MatElab）
- [色阶调整：累计直方图、三滑块与色带截断](levels-and-colormap-range.md)（已实施；2026-11-21 视觉返工后分段全量回归与 WSe₂ 真实窗口验收通过；v1.22.1 已发布 GitHub 与 MatElab，单进程全量的既有区间崩溃已在该版修复）
- [将色带选择并入“输出色带”](output-colormap-selector.md)（已实施；自动化与 WSe₂ 真实窗口验收通过；v1.22.1 已发布 GitHub 与 MatElab，人工视觉复核未执行）
- [三维不透明度曲线直接编辑](opacity-curve-control-points.md)（已实施；WSe₂ 真实窗口与 CPU/CUDA／出版／Blender 数据验收通过；v1.22.1 已发布 GitHub 与 MatElab，真实 Blender 进程渲染与人工视觉复核未执行）
- [不透明度曲线支持平滑、直线和垂直阶跃](opacity-curve-interpolation.md)（已实施；1988 项全量回归与 WSe₂ 真实窗口 56 项验收通过；真实 Blender 进程渲染及维护者人工视觉复核未执行；v1.22.4 已发布 GitHub 与 MatElab）
- [移除强度归一化卡片，改造独立不透明度曲线](independent-opacity-curve.md)（已实施；WSe₂ 验收待补，全量回归存在其他任务失败）
- [NiHITP 大体数据色阶与独立透明度滑条优化](independent-display-slider-performance.md)（诊断完成，待实施）
- [体渲染显示与质量改进](volume-display-quality.md)：首期已实现独立透明度、归一化、自定义参数和质量策略，复现 schema 2 与 Blender 独立显示（schema 10 起）已贯通，新建工程现为 schema 11；真实对照和开发冻结包验收通过，已随 v1.20.0 发布（2026-11-13），保留维护者人工视觉复核，不包含等值面。
- [Blender 体渲染工程导出](blender-scene-export.md)：当前五项预设新增十种统一大写 A 的小号文本，独立开关默认开启，字体打包、文本灯光链接及 schema 9 已实现，后续 schema 10／11 继续保留；v1.20.0 全量 1669 项测试、真实多页／八材质／WSe₂／窗口及 CPU／NVIDIA 最终冻结包验收通过；多视图共享预设随 v1.21.0 发布（2026-11-16），保留维护者人工视觉复核。
- [Blender 薄层长方体八材质预设](blender-box-materials.md)：八材质已合并为一个“薄层长方体”预设，一次生成八块统一橙色、默认参数的独立薄板；四种自发光／透射材质在右侧，四种受光材质及辅助灯在前侧并上移半层，移到数据体后八层高度交替；材质与布局设置区已移除，已随 v1.19.0 发布（2026-11-10），最新验证状态见主记录，保留维护者人工视觉复核。
- [MatElab 更新源接入](matelab-update-source.md)：已实现，v1.14.0–v1.16.0 均已对真实服务器完成发布；v1.16.0 起按新约定不再做回传下载校验；待界面人工验收。
- [MatElab 承载官方插件包，更新源同时决定官方插件目录来源](matelab-plugin-catalog.md)：已实施，已随 v1.26.1 发布 GitHub 与 MatElab（2026-12-11）；MatElab 记录含「插件」模块（22 个文件），只读核对 22/22 PASS，首次经客户端完整下载插件包并验签通过；真实窗口与冻结包验收未执行。
- [局部增强控件简化与锁定色带整合](enhancement-controls-simplify.md)：已实施并随 v1.14.5 发布（2026-10-19）；2026-10-20 色带复制/粘贴随 v1.15.0 发布；2026-12-04 背景归一化排除增强区域已并入 v1.25.1；剩余人工视觉与发行包验收见主记录。
- [局部增强交互性能（拖动帧时）优化](enhancement-render-performance.md)：P0、CUDA 映射、2D 复用与 ROI 异步已实施（2026-10-18）；真实窗口 3D 刷新 78.5 → 47.4 ms、空闲 3.9 ms、首次 ROI 去噪不再冻结界面；剩余 CPU 路线与发行验收。

已实施功能的剩余修复、人工验收和发布跟进从 [当前交接](../handoffs/README.md) 接续。EDC 瀑布图、插件管理和平带增强的详细方案由该入口按需链接。

新计划使用清晰主题命名，注明日期与状态，只写当前目标、负责范围（含必要接口约定）、验收标准与下一步。每个事项只维护一份当前状态主记录，索引只给入口。实施完成即移出本索引；有剩余事项时由交接入口指向主记录，全部关闭后连同材料归档到 `docs/archive/`。
