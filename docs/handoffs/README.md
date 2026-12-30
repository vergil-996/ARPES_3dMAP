# 当前交接

只在接续对应事项时打开下列主记录；新功能的待实施方案见 [计划索引](../plans/README.md)。
本索引按 2026-10-14 的仓库记录整理，不重新判定线上发布状态。主记录保留当时的验证范围；
“已发布”或自动化通过不能代替尚未执行的人工、视觉及安装验收。

## 开放事项与状态主记录

| 事项与适用范围 | 需要继续确认的内容 | 状态主记录 |
| --- | --- | --- |
| 界面、出版图与 Agent 三语支持 | 英德译文复核、原生三维交互与正式安装升级 | [语言切换验收](language-switching.md) |
| Windows 存储管理与数据迁移 | 跨账户、跨盘与正式安装升级验收 | [存储管理验收](storage-management.md) |
| BandScope Agent 权限、并行与视图扩容 | 模型计算的独立复核与原生三维负载 | [十组双重挑战和验收记录](bandscope-agent-pressure.md) |
| BandScope 插件、Agent 与 MCP 分阶段实施 | 桌面人工、真实模型、外部客户端及正式发行环境 | [实施主记录](../plans/bandscope-implementation-progress.md) |
| v2.4.0 发布 | 目标机安装升级、三语与存储迁移、冻结包 CUDA 计算 | [v2.4.0 发布](v2.4.0-release.md) |
| v2.2.2 发布 | 目标机安装、曲线裁剪与四图交互、冻结包 CUDA 计算 | [v2.2.2 发布](v2.2.2-release.md) |
| v2.2.1 发布 | 目标机安装、真实数据色带联动与冻结包 CUDA 计算 | [v2.2.1 发布](v2.2.1-release.md) |
| v2.2.0 发布 | 目标机安装、路径与曲线交互、冻结包 CUDA 计算 | [v2.2.0 发布](v2.2.0-release.md) |
| [v2.1.0 发布](v2.1.0-release.md)（2026-12-24 已发布 GitHub 与 MatElab） | 页面级多维去噪、三态显示平滑、色带全视图联动与路径切片出版已交付；签名仍为自签证书且未钉扎；真实模型复测、真实窗口人工视觉与交互、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.1.0 发布](v2.1.0-release.md) |
| [v2.0.0 发布](v2.0.0-release.md)（2026-12-19 已发布 GitHub 与 MatElab） | 两个安装器无 Windows 数字签名（证书 Secret 未配置，维护者裁定接受并如实记录）；干净环境断网启动两种安装版未执行；人工视觉复核、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.0 发布](v2.0.0-release.md) |
| [v2.0.1 发布](v2.0.1-release.md)（2026-12-19 已发布 GitHub 与 MatElab） | 签名证书为**自签**证书，用户端需导入公开证书才显示可信发布者，彻底消除提示需换公共 CA 证书再发补丁版本；客户端 `TRUSTED_SIGNER_CERT_SHA256` 暂未钉扎；干净环境断网首启、人工视觉复核、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.1 发布](v2.0.1-release.md) |
| [v2.0.2 发布](v2.0.2-release.md)（2026-12-19 已发布 GitHub 与 MatElab） | Agent 通用分析与插件崩溃保护已交付；签名仍为自签证书且未钉扎；真实模型自主选层盲测、干净环境断网首启、人工视觉、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.2 发布](v2.0.2-release.md) |
| [v2.0.3 发布](v2.0.3-release.md)（2026-12-20 已发布 GitHub 与 MatElab） | Agent 模型能力与请求恢复、工程编辑、科研分析核对、插件静态检查、任务恢复与同批只读并行已交付；Blender 工程索引分组与主题刷新已交付；签名仍为自签证书且未钉扎；真实模型盲测、真实网关联调、干净环境断网首启、人工视觉、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.3 发布](v2.0.3-release.md) |
| [v2.0.4 发布](v2.0.4-release.md)（2026-12-20 已发布 GitHub 与 MatElab） | MatElab 更新源安装包信息复用与下载刷新已修复；旧 2.0.0–2.0.3 客户端需通过 GitHub 更新源或手动安装一次本版；签名仍为自签证书且未钉扎；真实模型盲测、真实网关联调、干净环境断网首启、人工视觉、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.4 发布](v2.0.4-release.md) |
| [v2.0.7 发布](v2.0.7-release.md)（2026-12-23 已发布 GitHub 与 MatElab） | 插件扩展点、跨插件依赖与受控调用已交付；Agent Harness 简化已交付；PyQt5 依赖限制为 `<5.15.12`；签名仍为自签证书且未钉扎；真实模型复测、真实窗口人工视觉与交互、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.7 发布](v2.0.7-release.md) |
| [v2.0.5 发布](v2.0.5-release.md)（2026-12-21 已发布 GitHub 与 MatElab） | Agent 完成判定、写入操作历史与恢复已交付；二维切片悬浮定标工具与完整数据体导出已交付；签名仍为自签证书且未钉扎；真实模型盲测、真实网关联调、原生窗口定标人工视觉、干净环境断网首启、人工视觉、真实 Blender / Illustrator、冻结包内 CUDA 计算未执行 | [v2.0.5 发布](v2.0.5-release.md) |
| [BandScope 1.x 业务功能与交互恢复交接指令](full-pluginization-parity-prompt.md) | 按[六阶段计划](../plans/full-pluginization-parity.md)逐插件恢复和验收 | [全面插件化总计划](../plans/full-pluginization.md) |
| Wave 5 旧单体删除后失效的 1.x 脚本（86 个，2026-12-16） | 去留待维护者确认：先保留并逐条确认 / 现在全部删除 / 永久保留并标注 1.x 遗留；清单按类别列出旧导入与文档引用 | [Wave 5 失效脚本清单](wave5-legacy-scripts.md) |
| Agent 通用分析能力优化 | 阶段 0–3 已实施并随 v2.0.2 发布，离线回归/架构守护/目录审查通过；待真实模型盲测、人工视觉与冻结包验收 | [通用分析能力优化实施计划](../plans/agent-general-analysis.md) · [交接背景](agent-general-analysis.md) |
| Agent 插件工具与批量框选 | 真实模型自主选层、窗口定位和异常恢复 | [Agent 插件工具验收](agent-plugin-tools.md) |
| BandScope Agent 双模式、Skill 与插件制作（v1.28.0 已发布 GitHub 与 MatElab，2026-12-15） | 干净 CPU 与 NVIDIA 独立安装环境验收、安装器构建、冻结包内 Agent 窗口操作、维护者人工视觉复核与真实模型未通过案例；各阶段状态与未执行项以主记录为准 | [BandScope Agent 总体实施计划](../plans/agent-dual-mode.md) |
| Agent 找价带顶失败（2026-12-12 复盘，未定论；同一模型下内置 agent 选错能量层） | 归因归类与反事实评测（Q1–Q7）；目前只有单一会话轨迹与数值证据，对照实验未做 | [Agent 找价带顶失败](agent-vbm-slice-gap-2026-12-12.md) |
| ~~Agent 阶段 4 · 可信源码插件热加载~~（已由 [BandScope Agent 总体实施计划](../plans/agent-dual-mode.md) 取代） | 旧「开发中」页签已下线；原人工视觉与发行环境验收并入新计划阶段 8，状态以新主记录为准 | ~~[插件沙箱通道与会话内热加载](../plans/plugin-sandbox-hot-reload.md)~~（历史记录） |
| 裁剪工具与框选工具解耦（v1.26.1 已发布 GitHub 与 MatElab，2026-12-11） | 维护者人工视觉复核（标号可读性、浮窗观感、鼠标手感）、150% 分数 DPI、冻结包与安装器验收；四个被 `MAX_VIEWS = 6` 挡住的实窗脚本可在建页前关一个非活动视图后跑完 | [裁剪与框选解耦](../plans/crop-and-selection-decoupling.md) |
| MatElab 承载官方插件目录（v1.26.1 已发布 GitHub 与 MatElab，2026-12-11） | 真实窗口：切换更新源后官方插件页重取、MatElab 源下安装与重启生效；`--attach-plugins` 对既有记录追加模块未实测；冻结包与安装器验收 | [MatElab 插件目录](../plans/matelab-plugin-catalog.md) |
| 能量两点定标、独立 K0／E0 零点与定标窗口统一（原功能 v1.23.0 已发布；独立零点与「仅应用零点」已随 v1.24.0 发布 GitHub 与 MatElab） | 新零点的 WSe₂ 真实数据与维护者视觉／手感复核；仅应用零点的 NPZ／MAT 实窗保存回读；冻结包与安装器验收 | [能量与动量定标](energy-calibration-2026-11-26.md) |
| 2D 切片实时旋转与空间工具共存（v1.23.1、v1.23.2 已发布 GitHub 与 MatElab；v1.23.2 为连续拖动中间帧交付修复） | WSe₂ 轴切片脚本 4/7：30° 创建精确值与 −15° 预览相对独立参考最大差 1.4e-3／1.8e-3、45° 精确帧等待 90 s 超时，均待定位；维护者人工视觉复核（旋钮与 2D 框／3D 盒／路径节点共存、旋转后裁剪／裁空手感、避让布局、深浅主题）；冻结包与安装器验收 | [2D 切片实时旋转与空间交互工具共存](../plans/live-slice-rotation-interactions.md) |
| Z 轴旋转后的裁剪、裁空与分析页（v1.23.1 已发布 GitHub 与 MatElab） | 维护者人工视觉复核、真实鼠标手感与科研出图质量认可；冻结包与安装器验收 | [Z 轴旋转后的裁剪、裁空与分析页](../plans/z-rotation-crop-analysis.md) |
| 界面重做：深浅双主题与布局（v1.21.0／v1.21.1／v1.22.5 已发布 GitHub 与 MatElab） | 维护者人工视觉复核（两主题对比度与观感、折叠分组与窄栏、画布工具条与专注模式、滚轮手感、次级窗口、昼夜与不透明度插值开关动画）；高 DPI／多显示器；冻结包与安装器验收 | [界面重做](ui-redesign-2026-11-16.md) |
| 去噪管线重构（v1.22.5 已发布 GitHub 与 MatElab） | 维护者人工复核：六种方法在真实数据上的观感与耗时、参数分组布局、非局部均值与低秩 SVD 的开销；冻结包与安装器验收 | [去噪管线重构](denoise-pipeline-2026-11-23.md) |
| 输出色带菜单（v1.22.1 已发布 GitHub 与 MatElab；2026-11-21 自动化与 WSe₂ 真实窗口验收通过） | 维护者人工视觉复核（窄侧栏、深浅主题下的色名／色样／手柄观感与菜单滚动手感）；冻结包与安装器验收 | [将色带选择并入“输出色带”](../plans/output-colormap-selector.md) |
| 自动轴分配与扫描轴（v1.22.1、v1.22.5 已发布 GitHub 与 MatElab；v1.22.5 起滑块设置移入「重新分配轴」窗口） | 维护者人工复核：数据源卡片重设手感、轴分配窗口内滑块设置的布局、MAT／NPZ 歧义提示文案、温度与角度单位显示、同一文件两种分配的复现恢复；冻结包与安装器验收 | [自动轴分配](../plans/axis-assignment.md) |
| 画布悬浮工具栏与 Z 轴旋钮（v1.22.1 已发布 GitHub 与 MatElab） | 维护者人工复核：旋钮弹层拖动与数值输入手感、低高度布局、路径选段条显隐；高 DPI／多显示器；冻结包与安装器验收 | [画布工具栏与 Z 轴旋钮](../plans/canvas-toolbar-rotation-dial.md) |
| 色阶调整改造（v1.22.1 已发布 GitHub 与 MatElab） | 维护者人工视觉复核：累计直方图、胶囊手柄与输出色带房屋标记在深浅主题和窄栏下的观感；冻结包与安装器验收 | [色阶调整](../plans/levels-and-colormap-range.md) |
| 三维不透明度曲线（v1.22.1 已发布 GitHub 与 MatElab） | 维护者人工视觉复核：底轨加点、零点保留与 Delete 删除手感；真实 Blender 进程渲染对照；冻结包与安装器验收 | [三维不透明度曲线](../plans/opacity-curve-control-points.md) |
| 分级设置窗口（v1.22.1 已发布；插件管理／更新设置内嵌页随 v1.22.3 发布 GitHub 与 MatElab） | 维护者人工视觉复核：分级导航、两个内嵌页布局、窄窗滚动、深浅主题；完整 `verify_ui_themes.py` 真实数据主题流程；冻结包与安装器验收 | [分级设置窗口](settings-dialog-2026-11-21.md) |
| 我的分组与页面副本（v1.18.1／v1.19.0 已发布 GitHub 与 MatElab） | 拖动 / 粘贴手感、窄栏与多分组布局、真实数据跨源激活；嵌套子分组的深层布局；冻结包与安装器验收；分组不跨重启保留 | [我的分组与页面副本](page-groups-2026-11-02.md) |
| Blender 工程导出与八材质薄板（v1.19.0／v1.20.0／v1.21.0 已发布 GitHub 与 MatElab） | 维护者人工视觉复核（薄板高光／折射、弱信号与 Append 观感，多视图共享预设的重开与总览）；真实窗口取消按钮；冻结安装包与安装器验收 | [Blender 工程导出](../plans/blender-scene-export.md) · [八材质预设](../plans/blender-box-materials.md) |
| Blender 数据体两种外观（v1.20.0 已发布 GitHub 与 MatElab） | 维护者人工视觉复核：灰白合成体高光截断、内部连续性、遮蔽、偏色、弱带去噪及多页／Append 观感 | [柔和受光实施与验收](../plans/blender-volume-lighting.md) |
| 出版图矢量输出与文字拖动（v1.19.0 已发布 GitHub 与 MatElab） | 维护者人工视觉（SVG／PDF 矢量文字、拖动位置）；Illustrator 实机 `.ai` 转换；冻结包与安装器验收 | [出版图矢量输出](publication-vector-2026-11-10.md) |
| 截图方向标与色条拖动（v1.17.2 已发布 GitHub 与 MatElab） | 人工交互及发行包验收；大数据体与原坐标轴同开时的布局边界验证见主记录 | [截图方向标与色条拖动](screenshot-orientation.md) |
| 视图复现文件（v1.17.4 已发布 GitHub 与 MatElab） | 原生文件对话框、强制数据源选择及维护者交互验收；实现、自动化/真实数据检查与发布验证见主记录 | [视图复现文件](../plans/view-reproducibility.md) |
| 图片显示缺项与 Blender 配套复现配置（v1.20.0 已发布 GitHub 与 MatElab） | 维护者对原生 NPZ 选源、覆盖确认与日常交互的人工验收；冻结包未验收 | [结果复现配置与 Blender 配套配置](../plans/export-recipe-blender-sidecar.md) |
| E 轴翻转（2026-10-21 改为显示镜像；v1.17.1 已发布 GitHub 与 MatElab） | 维护者人工确认各视图翻转观感与出版图；冻结包验收 | [E 翻转验收](e-axis-consistency-acceptance.md) |
| 发行与插件安装（v1.13.0 主记录；v1.14.5 已于 2026-10-19 发布 GitHub 与 MatElab） | CPU/NVIDIA 冻结包、安装器端到端、官方目录在线安装；线上状态在接续发布时核验 | [v1.13.0 发布](v1.13.0-release.md) |
| 插件管理（v1.12.2 起，按当前源码复核） | C–F 真实窗口交互、旧未签名插件转官方来源的人工复核 | [插件管理实施记录](../plans/plugin-management-entry.md) |
| EDC 瀑布图插件（v1.13.0 / API 3；视图右键「处理分析」入口与 1.0.2 随 v1.22.3 发布 GitHub 与 MatElab） | 瀑布样例逐张人工视觉复核；视图右键菜单的人工操作手感 | [EDC 迁移交接](edc-waterfall-migration-2026-10-12.md) |
| 路径记忆（v1.12.5 起） | 原生文件对话框人工交互验收 | [v1.12.5 剩余检查](v1.12.5-release.md) |
| 轴积分与 1D 出图（v1.12.4 起） | 轴积分端点 / E 翻转真实窗口视觉验收、PDF 逐页人工检查 | [v1.12.4 剩余验收](v1.12.4-release-2026-10-10.md) |
| 局部增强（v1.14.3 起：色阶与映射跟随下拉框，「全部显示」时批量调整；2026-10-19 删除入口移至视图右键、下拉框改用 SiliconUI；2026-10-20 新增色带复制/粘贴，v1.15.0） | 人工视觉与拖拽手感验收、实窗 ROI 去噪、冻结包与安装器验收；2026-10-19 的自动化与 2D/3D 实窗命中验证已通过，真实鼠标手测待人工；可编辑下拉框数字键 1-4 冲突已修复；帧时改造已实施（3D 刷新 78.5 → 47.4 ms、空闲 3.9 ms、ROI 去噪后台化），见 [性能计划](../plans/enhancement-render-performance.md)；2026-12-04 背景归一化改为排除增强区域，已并入 v1.25.1（2026-12-04 发布 GitHub 与 MatElab），实窗验收待补 | [控件简化与修复主记录](../plans/enhancement-controls-simplify.md) |
| 3D 默认视角历史交接（v1.15.0 的方向自动校正已于 2026-11-28 移除） | 当前默认视角保持原始 E 索引方向，待真实数据人工视觉；既有底部卡片滚轮布局检查 1 项失败、冻结包与安装器验收 | [相机默认视角交接](camera-e-axis-default-2026-10-20.md) |
| ARPES 弱信号色阶（2026-10-17 源码修复） | 用户弱带视觉确认、非线性体渲染性能与发行包验收；性能跟进见 [性能计划](../plans/enhancement-render-performance.md) | [色阶映射修复](display-transfer-weak-signals.md) |
| 体渲染显示与质量（v1.20.0 已发布 GitHub 与 MatElab） | 维护者人工视觉复核：背景遮挡、弱带观感、体素台阶及 Blender/Cycles 与 VTK 的积分差异 | [体渲染显示与质量改进](../plans/volume-display-quality.md) |
| 活动裁剪框（2026-10-13 源码） | 人工手感及 1D / 对比 / 瀑布页视觉复核；Matplotlib 3.11.2 运行与修复后 CI 结果待核实 | [活动裁剪框验收](../archive/crop/interactive-crop-box.md) |
| 平带增强（现有插件） | 实测数据中的弱带增强效果人工确认 | [平带效果验收方案](../plans/flat_band_opacity_plugin_plan_2026-09-27.md) |
| 多数据源工作区（2026-10-20 源码与自动化通过，v1.16.0 已发布 GitHub 与 MatElab） | CPU/NVIDIA 路线显存占用与释放对照；切换动画、输入快捷键与根删除的鼠标/键盘人工验收 | [多数据源工作区](../plans/multi-data-source-workspaces.md) |

冻结包、安装器及在线安装的当前进度统一在发行主记录跟进；其他记录保留原验收快照，不把其中同类条目重复建立为新待办。
已实现的方案和已归档的开发记录可作为证据，接续时先读最新状态段，再按需查看设计正文。

## 需先核实的旧事项

- [裁剪后裁空排查](crop-erase-crash-2026-09-27.md)：重复 ROI 裁剪的坐标基准、VTK 掩膜取值两点当时未验证；时间积分 / 瀑布 / 曲线页真实拖动也未单独重跑。先核对后续实现和覆盖，再决定补验范围。
- [旧裁剪交接](../archive/crop/CROP_HANDOFF_2026-09-24.md)：3D 二阶导裁剪及部分真实窗口复核没有闭环证据。原实现清单、README 和旧 `page_image` 脚本路径仅供追溯，不直接作为开发指令。

历史发布、已结束实现和原始证据保留在本目录的日期记录及 [功能归档](../archive/)；
[版本发布说明](../archive/releases/) 按版本查阅，[CI OpenGL 排查](ci-no-opengl-2026-09-27.md) 仅在相关排查时阅读。
目录迁移追溯见 [迁移清单](../architecture/migration-map.md)。

接续任务更新对应主记录；索引只保留问题、适用范围和链接。新交接写明目标、负责范围、共享文件、
改动、验证结果与下一步；未执行检查明确标注，全部闭环后移出开放事项。
