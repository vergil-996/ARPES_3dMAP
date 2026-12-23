# BandScope 15 个随附插件的扩展能力审计

**阅读指引**　本文保留 2.0.5 的源码审计、隔离启动和定向探针证据。当前范围及决策以 [BandScope 插件扩展能力改进计划](https://chatgpt.com/space/page_adcaed6671548191ab9033684b906f26) 为准。[BandScope 六阶段实施任务与验收](https://chatgpt.com/space/page_902b7c6cdd4481919f1725e7f62d4d19) 列出分工、接口示例、依赖与验收方法。第 6 节给出仓库内的实施入口。候选接口尚未实现。

**结论**　优先让外部插件可以进入已有工作流。最明显的三处是去噪步骤、打开数据、已有页型的导出格式。前两处缺少业务插件读取第三方贡献的入口，第三处已有导出器协议，但页型和界面的格式筛选仍限制接入。另有一批能力已通过命令或扩展服务跨插件使用，适合先公开稳定的子集。

## 1. 审计口径

- 基线为工作区 `bd64f4b`、[产品清单](../../bandscope/builtin/product_manifest.json) 的 2.0.5、API 2.0、契约 2.0-rc1。工作区当时已有工作区服务、视图网格及其两份测试的修改，按在盘版本审计，未调整这些文件。
- 遍历清单指定的 15 个目录及其 215 份 Python 源文件，对照各插件 `plugin.json`、入口、服务与扩展点调用、[公共契约](../../bandscope/contracts/services.py)、[开发文档](../development/plugins.md)和相关测试。逐项追踪第三方从注册到使用的关键路径。下文标明实测的项目，其余为源码判断和建议。
- 使用仓库虚拟环境和 [tests 的隔离设置](../../tests/__init__.py)，Qt 离屏、临时数据根、关闭外部插件自动加载。启动 `KernelRuntime` 后先读注册表，再用 `activate_plugin_object` 注入两个内存测试插件。合成数据为全 1 的 2×3×4 三维体，未打开原生 VTK 窗口。额外查看四个独立官方插件的清单，不把它们计入随附插件。
- 判断能否接入时，分别检查清单能否声明、运行时能否发现、原入口是否展示、实际操作是否执行、状态能否正确保存和恢复、停用后是否仍有旧结果。只在旁边添加按钮，无法证明能进入原有算法列表。
- 下文的“服务”指可调用的能力，“扩展点”指宿主收集多方贡献的入口，“事件”指状态变化通知。替换整个核心提供者另有显式选择和回退流程，不计作给原功能增加一种选项。

## 2. 启动实测与清单对照

15 个插件全部激活。9 个核心服务和 3 个业务扩展服务均已注册。核对 9 个核心 Protocol 的可调用方法名，未见缺项，未据此判定签名、行为或替换兼容。另有 4 个内核管理或归属查询服务，不计入业务服务。

共 135 项贡献。公共契约的 10 个扩展点中，9 个在此次启动有贡献。关闭内核后扩展点记录和事件订阅均为 0。计数反映注册表中的对象，包括尚未显示的界面项，不含稍后按需创建的缺失页占位。

| 扩展点 | 数量 | 谁读取或使用 |
|---|---:|---|
| `agent.tools` | 52 | Agent 工具目录，另有自身内建工具 |
| `ui.slot` | 50 | 外壳、画布内菜单和工具栏 |
| `ext.page_types` | 13 | 工作区、画布、持久化、导出等 |
| `ext.settings_pages` | 6 | 外壳设置页 |
| `ext.canvas_tools` | 5 | 画布查找工具并仲裁交互 |
| `ext.exporters` | 4 | 导出服务，格式先受页型约束 |
| `ext.canvas_test_surfaces` | 2 | 离屏自测的二维、三维测试面 |
| `ext.shell_regions` | 2 | 外壳的页面树和视图区 |
| `ext.source_transforms` | 1 | 数据快照使用的共享源变换，由去噪贡献 |
| `ext.volume_display_hooks` | 0 | 画布及复现、导出相关路径。独立插件 [flat_band_opacity](../../plugins/flat_band_opacity/plugin.json) 使用该点 |

### 各插件的提供与依赖

插件省略 `builtin.` 前缀，核心服务省略 `core.` 前缀。`?` 表示清单声明可选。界面列只计 `ui.slot`，工具列只计 `agent.tools`，其余贡献列列出其他扩展点的数量。

| 插件 | 提供服务 | 清单消费服务 | 界面 | 工具 | 其余贡献 |
|---|---|---|---:|---:|---|
| shell | shell | workspace?、updates? | 2 | 0 | 设置 2 |
| workspace | workspace | canvas?、shell? | 1 | 0 | 区域 2 |
| data | data、compute | workspace? | 1 | 0 | 设置 1 |
| canvas | canvas、`builtin.canvas.state` | data?、shell? | 2 | 0 | 设置 1、测试面 2 |
| updates | updates | 无 | 0 | 0 | 设置 1 |
| display_controls | `builtin.display_controls.state` | shell?、workspace?、data?、canvas? | 9 | 4 | 页型 1 |
| denoise | `builtin.denoise.pipeline` | shell?、data?、compute? | 1 | 3 | 源变换 1 |
| crop_selection | 无 | canvas、workspace、data、shell? | 3 | 11 | 画布工具 2 |
| local_enhancement | 无 | shell、workspace、data、compute?、canvas | 6 | 4 | 画布工具 1 |
| slicing | 无 | shell、workspace、data、canvas | 11 | 4 | 页型 3、画布工具 1 |
| spectral_analysis | 无 | shell、workspace、data、compute?、canvas | 8 | 10 | 页型 9 |
| calibration | 无 | shell、workspace、data、canvas | 1 | 5 | 画布工具 1 |
| persistence | persistence | shell?、workspace?、data?、canvas? | 1 | 2 | 缺失页型按需注册 |
| export | export | shell?、workspace?、data? | 3 | 3 | 导出器 4 |
| agent | agent | shell、workspace、data、canvas、compute?、persistence?、export? | 1 | 6 | 设置 1 |

### 清单无法完整描述运行时

1. [服务常量](../../bandscope/contracts/services.py#L82)有 10 个扩展点，[清单模型](../../bandscope/contracts/plugin.py#L96)与[校验器](../../bandscope/kernel/manifest.py#L34)只有 9 个贡献字段，缺 `source_transforms`。[Agent 自省](../../bandscope/builtin/agent/contracts_introspection.py#L158)能枚举全部 10 个常量，但单独维护的字段映射只有 7 项，另缺 `shell_regions` 和 `canvas_test_surfaces`。应让校验、文档、自省和工程模板共享同一份定义。
2. 清单有时填槽位或锚点，有时填具体条目。例如 [slicing](../../bandscope/builtin/slicing/plugin.json) 的 `ui_slots` 有 8 项，实测注册 11 个控件或动作。应分别记录目标槽位、锚点、贡献 ID 与动态产生的条目，不能按数量不等直接报错。
3. 启动时观察到 [data](../../bandscope/builtin/data/entry.py#L299) 查询 `core.shell`、[slicing](../../bandscope/builtin/slicing/entry.py#L403) 查询 `core.compute`，两者都没有在各自清单声明该项。按需路径还有 [persistence](../../bandscope/builtin/persistence/service.py#L629) 查询三个业务服务、[export](../../bandscope/builtin/export/service.py#L772) 查询持久化服务等。可选依赖也值得记录，以支持制作工具提示和缺失诊断。当前[依赖排序](../../bandscope/kernel/lifecycle.py#L616)跳过可选服务。
4. [公共事件](../../bandscope/contracts/services.py#L112)含 17 个主题常量。跨插件另有选区、画布菜单、相机、显示样式、定标等本地字符串主题。应优先稳定已有多个消费者的事件，注明对象 ID、修订号、发出时机和订阅释放。拖动预览与已提交的数据变更要分开。

## 3. 逐插件审计

### 01 · shell　外壳

[界面契约](../../bandscope/contracts/ui.py#L20)有 11 个稳定槽位、52 个标准锚点、2 个结构区域。[槽位规划](../../bandscope/builtin/shell/slots.py#L237)还允许在既有槽位补充自定义锚点。可贡献按钮、菜单、卡片、设置页，或通过外壳执行命令。自定义锚点只决定控件放在哪里，无法向卡片内的算法目录加选项。

**建议**　复用现有布局。给[命令注册和执行](../../bandscope/builtin/shell/service.py#L562)补上可查询的公开命令描述、参数、回执、可用条件与所属插件。只公开业务命令，保留管理调用的现有授权边界。验收时停用插件，验证菜单、快捷键、命令和设置入口一起移除。

### 02 · workspace　工作区

通过 [PageTypeProvider](../../bandscope/contracts/canvas.py#L411) 和 `core.workspace` 已能新增页型、建页、复制、切换视图、更新参数。页型工厂通过贡献方上下文调用。[页型查找](../../bandscope/builtin/workspace/service.py#L472)首个同名项胜出。[分组](../../bandscope/builtin/workspace/service.py#L1784)和批量管理存在于实现中，公共协议只覆盖其中一部分。

**建议**　保留页型扩展点，补充可选的页面能力描述，例如空间轴、光谱轴、是否支持选区和可导出的数据种类。优先让第三方页型能进入已有分析和导出。按实际需要再公开页面分组操作。验收同一类第三方页面的复制、重载、失去提供者和恢复，保持已有六视图约束。

### 03 · data　数据和计算

加载数据经过[打开对话框](../../bandscope/builtin/data/ui_controller.py#L43)和[文件解析](../../bandscope/builtin/data/service.py#L118)，数据格式目前是 NPZ、MAT，复现文件另走配方路径。已有 `core.data` 只读快照、派生体登记及 `core.compute` 的[任务调度、取消和预算](../../bandscope/builtin/data/compute_service.py#L565)。第三方可自行读文件再登记派生体，但新格式无法直接加入统一打开流程。

**建议**　优先增加读取器贡献。提供格式说明、轻量探测、读取结果、轴候选、单位和来源。宿主负责冲突选择、取消、轴分配、登记、恢复与清理，文件选择、命令和配方重开使用同一入口。先验证两个读取器认领相同后缀、用户取消、无物理单位和大体数据。无需为每个算法另建计算服务。

[源变换](../../bandscope/builtin/data/service.py#L1602)按注册顺序处理快照，单项抛错可记录告警后继续。对要求严格复现的科学处理，应另有显式顺序、失败状态和来源记录，不能把当前变换顺序当作用户编辑的处理管线。

### 04 · canvas　画布

已有[工具查找与仲裁](../../bandscope/builtin/canvas/service.py#L3212)、叠加层、射线拾取、坐标映射、刷新订阅、画布测试面。显示钩子只给能量轴不透明度提供倍率。[画布状态服务](../../bandscope/builtin/canvas/state_facade.py#L40)还有相机、范围和轴标题等操作，[渲染和菜单事件](../../bandscope/builtin/canvas/topics.py)由随附插件自行约定。

**建议**　新测量工具、绘制工具先走现有画布工具和叠加层。优先稳定视口范围、相机快照、命中位置和菜单目标上下文，分别定义只读查询与修改命令。新增显示效果时逐项约定预览、出版图和数值导出的语义。验收二维、三维视图切换、抢占和停用后图层清理。

### 05 · updates　更新

外部可通过 `core.updates` 查询来源、检查更新及下载官方插件。实测来源为 GitHub、MatElab。[来源协议及归一化](../../bandscope/builtin/updates/sources.py#L20)位于随附插件内部，未知来源会回到默认值。已有内部协议并不代表第三方能在设置中注册来源。

**建议**　维持官方源、签名策略与安装决策的现有边界。若将来需要实验室镜像，独立评估来源配置、授权和验签，普通业务扩展无需获得更新凭据或更改信任配置。此次只查询来源列表，未发起联网更新。

### 06 · display_controls　显示控制

主页、相机、色阶、透明度、区间和时间条已经通过标准入口贡献。[显示状态服务](../../bandscope/builtin/display_controls/state.py#L1026)对内支持样式和相机操作。[色带选择器](../../bandscope/builtin/display_controls/colormap_selector.py#L191)遍历[共享选项表](../../bandscope/rendering/color_mapping.py#L119)，[程序同步](../../bandscope/builtin/display_controls/colormap_selector.py#L368)会忽略列表外名称。仅给 Matplotlib 注册色带无法完成界面接入。

**建议**　开放轻量色带贡献，提供稳定 ID、名称、可序列化采样表与特殊值策略。统一供选择器、局部增强、出版图和 Blender 使用。优先公开按页读取和提交显示样式的最小接口，保留控件绑定与缓存为内部实现。验收缺插件时仍可重现冻结色带，并明确显示来源。

### 07 · denoise　去噪

主入口有四处限制。[弹窗](../../bandscope/builtin/denoise/pipeline_widget.py#L38)固定六种算法，[参数控件](../../bandscope/builtin/denoise/pipeline_widget.py#L180)按名称分支，[配置规范化](../../bandscope/processing/denoise_config.py#L93)拒绝未知方法，[引擎](../../bandscope/processing/denoise_engines.py#L301)只分派已知算法。[管线](../../bandscope/builtin/denoise/pipeline.py#L393)显式读取未应用源变换的原始体，计算完成后才通过源变换共享结果。[恢复状态](../../bandscope/builtin/denoise/pipeline.py#L279)遇到未知方法可能直接返回，旧管线仍在。

**建议**　首个端到端试点由去噪插件维护算法目录。内置六种和外部算法共用同一发现与校验路径。算法贡献稳定 ID、版本、参数说明、维度与逐帧或跨帧语义、执行函数。宿主管节点 ID、顺序、界面、只读输入、同形输出校验、取消、缓存和复现。缓存计入提供者与版本，热重载令旧任务失效。旧中文名和别名继续迁移，缺失的启用节点保留参数与位置并阻止无提示重算。Agent 与界面查询同一目录。

### 08 · crop_selection　裁剪和框选

已有两种画布工具，以及[选区命令](../../bandscope/builtin/crop_selection/entry.py#L39)、[事件](../../bandscope/builtin/crop_selection/model.py#L44)和[几何重映射](../../bandscope/builtin/crop_selection/selection_geometry.py#L81)。[能谱分析](../../bandscope/builtin/spectral_analysis/runtime.py#L512)已经用 `builtin.crop_selection:list_selections` 获取框选。第三方能绘制新图形，但绘制成功不会自动让它参与选区列表、裁剪、换轴和积分。

**建议**　先公开按页查询的选区快照，含选区 ID、活动项、修订号、轴、坐标系及有效范围。草稿与提交分离。新增多边形等形状前，明确掩膜、边界包含规则、重映射与各消费者支持矩阵。验收换轴和定标前后同一物理区域的积分。

### 09 · local_enhancement　局部增强

[状态模型](../../bandscope/builtin/local_enhancement/state.py#L43)管理区域、背景、锁定和样式。[控制器](../../bandscope/builtin/local_enhancement/controller.py#L534)写回页面，并与显示控制同步目标和样式。区域编辑工具和四个 Agent 动作可用，新增区域效果还缺少挂接和组合约定。

**建议**　先公开区域目标和样式变更的读取、提交与事件。明确选区和增强区域间的转换关系，避免把二者视为同一个状态。等区域重叠顺序、透明度、边界及冻结导出有明确定义后，再开放按区域应用的显示效果。验收锁定区域不会被批量操作意外改写。

### 10 · slicing　切片

贡献轴积分、裁剪轴积分、路径切片三种页型，以及路径工具、菜单和 Agent 动作。[运行时](../../bandscope/builtin/slicing/runtime.py#L891)负责生成和冻结来源，[路径页](../../bandscope/builtin/slicing/path_pages.py#L763)直接创建 `PathSliceSampler`。外部插件可以新建派生页，不能给原路径工具直接增加另一种采样方法。

**建议**　先稳定当前切片上下文，包含来源、轴、路径、厚度、区间、扫描帧与坐标单位。需要多套采样方法时让路径页消费采样器贡献，保持路径编辑、预览和结果导出的坐标一致。验收非均匀轴、反向轴与切换时间帧。

### 11 · spectral_analysis　能谱分析

有九种页型，含通用单曲线、多曲线和二维图。可借用现有槽位、页型和计算服务实现独立分析。[动作可用条件](../../bandscope/builtin/spectral_analysis/common.py#L167)按主页、轴积分页及轴索引判断；[结果重算](../../bandscope/builtin/spectral_analysis/recompute.py#L42)按具体操作实现。第三方页即便有相同的光谱轴，也不会自动获取同样的 EDC 入口。

**建议**　分开解决两个方向。其一，外部页声明所提供的数据与坐标，使内置分析可按语义接收。其二，外部分析声明适用条件、参数、运行方式和结果种类，复用选区、菜单、通用结果页、重算和导出。先用自定义曲线分析验证。待出现可复用的拟合工作流，再决定模型、背景和优化器是否各自需要扩展点。

### 12 · calibration　定标

[定标运行时](../../bandscope/builtin/calibration/runtime.py#L481)区分动量、能量与归零，原位修改经 `builtin.data.apply_calibration` 命令，另存走派生体登记。[切片定标工具](../../bandscope/builtin/calibration/slice_tool.py#L211)提供交互。第三方可自建工具计算坐标，现有流程没有可选的定标求解器目录。

**建议**　优先稳定轴快照、单位、数据代次和定标提交回执。新求解器只返回候选坐标与依据，原位写入、派生体、选区重映射、视图刷新和 `builtin.calibration.applied` 由宿主协调。验收轴长不符、旧代次和用户取消，不得留下部分更新。

### 13 · persistence　持久化

[页型占位](../../bandscope/builtin/persistence/service.py#L157)可在提供者缺失时保留页面。配方的[环境捕获](../../bandscope/builtin/persistence/service.py#L967)和[去噪恢复](../../bandscope/builtin/persistence/service.py#L2067)认识特定业务服务。当前缺失页型保护不会自动覆盖一个仍存在的页面中的外部算法、色带或采样方法。

**建议**　先给可复现的贡献定义嵌套记录，包含宿主对象、提供者、贡献 ID、算法版本、参数版本、原始参数和执行状态。记录未知项时原样写回，不自动套用同名或默认算法。区分冻结结果仍可查看和完整管线可重算。验收卸载、保存、重装、迁移后的往返及失败回滚。

### 14 · export　导出

[格式列表](../../bandscope/builtin/export/service.py#L146)来自页型和轴积分补充规则；[执行路径](../../bandscope/builtin/export/service.py#L406)会先拒绝未声明的格式，再看页面载荷与导出器。[对话框](../../bandscope/builtin/export/service.py#L854)还单独筛选 MAT、NPZ、TXT、CSV 等数据格式。仅贡献 `ext.exporters` 无法把新格式加到原主页。

**建议**　扩充既有导出器的适用性声明，允许页型明确授权基于标准只读快照的外部格式。菜单、对话框、命令、Agent 和执行路径共用同一格式解析结果。保留页型自有载荷、出版图及缺失提供者的约束。验收外部格式能在兼容页出现并写出，在不兼容页不可选，原有格式不会被同名贡献顶替。

### 15 · agent　智能助手

[动态目录](../../bandscope/builtin/agent/runtime.py#L1325)可吸收外部工具，[契约查询](../../bandscope/builtin/agent/contracts_introspection.py#L158)可读取宿主定义。实测去噪已有配置应用、状态查询、节点修改三种工具，没有查询全部可选算法的同类入口。更普遍的问题是声明能被看见，并不代表某项操作当前可用。

**建议**　让插件制作工具查询“契约定义、当前提供者、可用贡献及不可用原因”。区分查看目录、计算预览、修改项目和导出文件的权限。扩展点注册不自动生成可执行 Agent 动作。算法目录可由已授权的通用操作消费，避免每个算法都增加同义工具。

## 4. 实测证据与验收边界

下表均为本次隔离进程观察。探针从公共上下文贡献和查询；控件、注册表及内部判定函数只用于核对，不能作为第三方开发依赖。

| 核对内容 | 操作及结果 | 解释 |
|---|---|---|
| 清单 | 用 `integral_demo` 原清单作对照，校验为 `ok`。将 `contributes` 分别换成 `source_transforms`、`denoise_methods`、`audit.owner.methods`，均为 `manifest_invalid`。试加顶层 `defines_extension_points`，校验通过但模型未保留 | 不能仅靠追加 JSON 字段发布新协议 |
| 去噪 | 对试验名 `ext.denoise_methods` 贡献 1 条描述，再构造控件，弹窗仍为 6 项。用新方法设置管线报未知方法 | 注册表可写，现有去噪消费者不会读取 |
| 恢复 | 先设置高斯，再调用管线恢复，传入中值和未知方法。前后状态相同 | 旧状态有被误认为已恢复的风险。此处只测管线恢复，未测整份配方载入 |
| 数据 | 贡献加 2 的源变换，快照均值从 1 变 3，关闭变换为 1，停用提供者后仍为 1，数组均只读 | 源变换有效，与去噪步骤的语义不同 |
| 导出 | 在内存插件注册第五个导出器，目标格式 `auditfmt`。实建的 `builtin:home` 仍只列 `npz`、`mat`，调用导出得 `unsupported_format` | 需贯通格式发现、选择与执行 |
| 选区 | 通过外壳命令查询合成主页，成功返回 `page_id`、`view_id`、`active_id`、`creation_revision` 和 `entries` 等字段 | 已有跨插件调用基础，未测非空复杂几何 |
| 分析 | 调用 EDC 可用性判定，同传 `axis_index=0`，`builtin:axis_integral` 为真，试验页型 `audit.demo:map` 为假 | 仅验证判定函数，未模拟整个第三方页 |
| 自定义点 | 插件 A 枚举插件 B 向 `audit.owner.methods` 贡献的函数，传入 1 得 4。停用 B 后查询为 0 项，A 预先保存的普通函数仍返回 4 | 注册表已清理，外部强引用到的普通函数并未失效。未观察到越权写入 |
| 外部目录与热重载 | 临时源码目录中放入两个独立插件，均以空 `contributes` 通过发现。先后两种顺序启动均为 17 个插件激活。输入 3，贡献函数从乘 2 热重载为乘 5。重新查询得到 15，旧引用仍算出 6，停用后重新查询为空，旧引用仍为 6 | 已能跨包消费自定义名称。重新查询能拿到新版，缓存普通函数可能产生过期科学结果 |

**目录探针的范围**　另开两个隔离进程，显式传入临时外部插件根。消费方 `lab_fit` 注册查询服务，贡献方 `lab_lines` 调用 `ctx.contribute("lab_fit:models", fn)`。第二轮把消费方和点前缀改成 `z_lab_fit` 以交换激活顺序。两轮都在双方激活完成后调用查询服务，随后重载、停用贡献方。使用的只是数值函数，未构造拟合窗口、执行拟合或验证安装包。两次关闭内核后扩展点记录均为 0。

**复核入口**　用仓库虚拟环境先导入 `tests` 完成隔离，创建 `QApplication` 和临时 `data_root`，设置独立派生体目录。令 `KernelRuntime(load_external_plugins=False)` 启动后，按 `extensions.all_records()` 的 `owner_plugin_id` 和 `extension_point` 分组，按 `services.service_ids()` 查询归属。再注入探针，停用贡献者，最后关闭内核并复核记录数。启动期查询只反映走到的分支，不能据此认定未出现的服务永远不用。

**相关既有测试**　[第三方页型、热重载与归属](../../tests/integration/test_v2_vertical_slice.py)、[去噪控件](../../tests/builtin/test_denoise_pipeline_widget.py)、[去噪管线](../../tests/builtin/test_denoise_plugin.py)、[色带选择器](../../tests/builtin/test_display_controls_colormap_selector.py)、[缺失页往返](../../tests/builtin/test_persistence.py#L521)、[导出器](../../tests/builtin/test_export.py#L1144)、[Agent 自省](../../tests/builtin/test_agent_plugin.py#L280)、[扩展点集合守护](../../tests/architecture/test_pluginization_invariants.py#L861)。这些是后续回归入口，本轮未执行测试套件。未做真实数据、原生窗口、外部包安装、冻结包、联网或真实模型验收。

## 5. 审计之后，如何开放自定义扩展点

**已确定首版允许第三方与随附插件同等定义和使用扩展点，覆盖全部 15 个随附插件。** BandScope 维护跨插件共享的数据语义、发现和生命周期。具体插件负责决定自己界面里什么位置接受贡献、如何校验以及如何执行。给内核一个新 ID 无法让某个现有下拉框自动理解它。

### 三种选择

| 选择 | 对原去噪窗口的帮助 | 对第三方插件互相扩展的帮助 | 主要代价 |
|---|---|---|---|
| 只增加官方命名的点 | 去噪插件实现消费后即可用 | 每类新工作流都要等宿主发版 | 宿主长期维护不断增长的业务清单 |
| 直接约定任意字符串 | 同样需要去噪插件改造 | 今天即可在运行时互相发现 | 没有统一所有权、版本、可用性和失效保证，制作工具难以查找 |
| **保留官方契约，增加插件自有的具名扩展点** | 用去噪验证内置与外部算法同权 | 新领域可独立发布协议和贡献包 | 要补静态声明、受控调用、兼容诊断和生命周期测试 |

当前 [PluginContext](../../bandscope/contracts/plugin.py#L206) 已有服务注册、获取、贡献与枚举。[注册表](../../bandscope/kernel/registry.py#L200)保存提供者与实例标识，但 [contributions](../../bandscope/kernel/lifecycle.py#L254) 返回原始对象。普通插件无权调用[内部归属和上下文查询](../../bandscope/kernel/lifecycle.py#L1446)。现有[服务代理](../../bandscope/kernel/registry.py#L423)保护的是服务调用，不能推导出扩展项的原始回调也自动失效。

### 两个例子说明责任边界

- **原有去噪面板**。去噪插件定义“去噪方法”，候选公共 ID 为 `ext.denoise_methods`。独立包提供 `lab_filter:adaptive`。同一方法可以添加两次，各有节点 ID 和参数。使用者可以编辑、排序、禁用和保存。另一插件如果只想查询或修改管线，调用管线服务即可，无须贡献算法。
- **完全由外部插件拥有的拟合面板**。假设 `lab_fit` 定义 `lab_fit:models`，`lab_lines` 提供 `lab_lines:asymmetric`。模型只进入声明接收它的拟合面板。拟合面板负责解析自变量、单位、初值、边界与拟合结果。宿主无需知道具体公式。若外部插件只想展示独立分析结果，仍可直接用已有页型、工具和计算服务。

### 接口设计建议

1. **静态发现**。单独描述“我定义的点”和“我向哪个点提供什么”。定义携带所有者、稳定点 ID、契约版本、说明、参数与输入输出约束；贡献携带目标点、可接受版本范围、稳定贡献 ID 和实现入口。声明可在不导入实现时检查。保留现有 2.0 字段，给新增声明设最低宿主版本，防止旧宿主忽略新字段后误加载。正式字段名和协议版本待定。
2. **归属和冲突**。插件自有点用完整插件 ID 限定，官方 ID 由公共契约指定负责人，所有权取自激活实例。同名显示文本允许共存，界面标明来源。重复稳定 ID 给出明确诊断。现有[页型](../../bandscope/builtin/workspace/service.py#L472)和[工具查找](../../bandscope/builtin/canvas/service.py#L3212)取首个匹配，[Agent 目录](../../bandscope/builtin/agent/runtime.py#L1372)按键后写覆盖。不能让这种顺序差异决定计算结果。
3. **依赖和动态变更**。必需依赖参与安装检查、版本匹配和激活排序。可选贡献在目标不存在或不兼容时单独标记不可用，其他功能继续工作。支持先后两种加载顺序，注册、释放、回滚、重载都触发目录变更。定义方无需反向依赖每个贡献包。
4. **调用与失效**。对新点提供只读描述和受控调用句柄，使用时核对双方实例、贡献是否仍注册和协议版本。禁止转交宿主的特权上下文。任务完成时再核对提供者实例、数据代次和节点修订。已释放句柄拒绝继续调用，过期结果不得提交。插件仍在同一进程，这一机制只约束协议调用，无法撤销已交出的任意 Python 引用。
5. **科学复现**。分离点的接口版本、算法实现版本与参数版本。配方保存稳定身份和参数，不保存实例令牌或可执行对象。缺失、版本不兼容和执行失败分别显示。保留缺失节点的位置、原参数和开关。缺失的启用节点暂停受影响的重算与导出，用户确认跳过后生成有差异记录的新结果。只有独立且可核验的数值快照可供离线查看。
6. **统一发现**。插件管理页、Agent、自测和文档读取同一目录，能回答“谁提供、为什么不可用、支持哪些数据、在哪个原有入口能使用”。普通贡献不会因此得到文件写入、项目修改、更新发布或宿主管理权限。

## 6. 六阶段实施入口与回归依据

下列为实施建议。集成维护者先统一公共契约、内核、共享外壳、打包与 CI。各插件在自己的目录内完成入口、状态、迁移和测试，逐项对照第 3 节。阶段一至三依次完成，阶段四按数据流接入。阶段五可在阶段二后开始，阶段四完成后联调。阶段六核对首版交付证据。

### 一　清单、服务与兼容

- 从[清单模型](../../bandscope/contracts/plugin.py)、[公共服务](../../bandscope/contracts/services.py)、[静态校验](../../bandscope/kernel/manifest.py)、[版本判断](../../bandscope/kernel/compat.py)入手。对齐第 2 节的 10 个公共点、9 个清单字段与 7 个自省映射，允许插件声明自有点、贡献和依赖。
- 新依赖默认可选，声明必需后参与启用判断。保留旧 `consumes_services` 省略 `optional` 时按必需处理的行为。新模板明确写出可选服务，用 `requires_app` 排除不支持新字段的宿主。
- 先扩展[清单兼容测试](../../tests/kernel/test_compat_manifest.py)。隔离读取两份第三方清单，验证未导入代码即可查出定义、目标、版本冲突与错误归属。旧包在新版能用，使用新字段的包在 2.0.5 被拒绝。

### 二　依赖、调用与版本切换

- [注册表](../../bandscope/kernel/registry.py)和[生命周期](../../bandscope/kernel/lifecycle.py)负责绑定、撤销、依赖排序和变更通知。[插件管理](../../bandscope/kernel/plugin_manager.py)与[登记表](../../bandscope/kernel/plugin_store.py)分开记录启用意愿与暂停原因。停用或卸载前列出直接与间接影响，确认才联动暂停，恢复时尊重手动停用与隔离。
- [计算服务](../../bandscope/builtin/data/compute_service.py)分别跟踪任务状态和函数实际退出。更新默认等待，用户也可取消计算。两条路径都须等调用退出且结果已提交或作废才允许切换。失败时恢复旧包、状态和依赖。
- 在[注册与释放测试](../../tests/kernel/test_registry_lifecycle.py)、[管理测试](../../tests/kernel/test_plugin_manager.py)和[集成用例](../../tests/integration/test_v2_vertical_slice.py)复测第 4 节的两个普通插件。两种加载顺序都能运行，重载后输入 3 得 15，旧句柄不可再算出 6。

### 三　去噪与参数编辑器

- [去噪界面](../../bandscope/builtin/denoise/pipeline_widget.py)、[管线](../../bandscope/builtin/denoise/pipeline.py)和 Agent 共用算法目录。六种内置方法和独立包通过同一路径进入“添加去噪步骤”。[界面契约](../../bandscope/contracts/ui.py)容纳自动表单与完整自定义编辑器，校验和参数迁移不依赖 Qt。
- 用只读输入逐节点计算。核对形状、轴、提供者实例、数据代次与节点修订后提交。旧名称按明确映射迁移，缺失项按第 5 节处理。验证同一算法添加两次后可独立调参、重排、禁用、另存和恢复。重载中的旧窗口与旧任务均不得写回。
- 回归[去噪控件](../../tests/builtin/test_denoise_pipeline_widget.py)、[数值管线](../../tests/builtin/test_denoise_plugin.py)与[持久化](../../tests/builtin/test_persistence.py)。另测三维、四维逐帧和跨帧，比较两种界面与无界面调用的结果。

### 四　按产品清单逐项接入

| 批次与目录（`bandscope/builtin/` 下） | 跨模块验收 | 现有测试入口示例 |
|---|---|---|
| 4A　`shell`、`workspace`、`data`、`canvas` | 命令、页型数据语义、读取器、视口与工具。一个文件多选同形异值的两组数据，各自登记，重排后仍能定位，关闭一组不影响另一组 | [打开数据](../../tests/integration/test_v2_data_load_command.py)、[工作区](../../tests/builtin/test_workspace_service.py) |
| 4B　`display_controls`、`crop_selection`、`local_enhancement`、`denoise` | 色带、选区、锁定区域和管线状态分别归属。跨页验证样式、掩膜、锁定和缓存，源级去噪仅应用一次 | [色带](../../tests/builtin/test_display_controls_colormap_selector.py)、[选区](../../tests/builtin/test_crop_selection_geometry.py)、[局部状态](../../tests/builtin/test_local_enhancement_state.py) |
| 4C　`slicing`、`spectral_analysis`、`calibration` | 接入采样器、分析动作、定标求解器。用相同坐标和选区核对预览、重算及导出。取消或过期不得留下部分定标 | [路径](../../tests/builtin/test_slicing_path.py)、[分析](../../tests/builtin/test_spectral_analysis_plugin.py)、[定标](../../tests/builtin/test_calibration_plugin.py) |
| 4D　`persistence`、`export`、`updates`、`agent` | 按读取器和数据集键恢复，导出器声明范围，用户从支持项选择。升级影响、缺失项与实际执行记录在界面和 Agent 一致 | [导出](../../tests/builtin/test_export.py)、[更新](../../tests/builtin/test_updates_service.py)、[Agent](../../tests/builtin/test_agent_plugin.py) |

导出的四种用户选择对应三种已有快照。当前视图用 `displayed_current`，页面数值用 `page_raw`，完整处理数据和原始强度都用 `source_raw`，分别开启与关闭 `include_source_transforms`。用逐帧不同的值核对方向、求和、裁剪、掩膜和处理记录。页面与格式不兼容时给出原因，禁止静默更换范围。

### 五　管理界面、Agent 与插件制作

- [契约自省](../../bandscope/builtin/agent/contracts_introspection.py)、插件管理和各业务入口共用定义、提供者、可用性和失败原因。查询、计算、项目修改、文件写入与管理操作保留各自授权检查。
- [工程](../../bandscope/kernel/projects.py)、[试用](../../bandscope/kernel/trial.py)与[隔离自测](../../bandscope/kernel/selftest_runner.py)支持显式选择两个工程，绑定双方内容摘要和版本，任一修改后重新验证。提供定义点、贡献算法、读取器和导出器模板，同步[插件开发文档](../development/plugins.md)。
- 从新建工程走到安装、升级、停用和卸载，覆盖未授权、坏版本、缺包和旧目录选择。复查[试用](../../tests/kernel/test_projects_trial.py)及[自测](../../tests/kernel/test_selftest_runner.py)的单工程兼容性。

### 六　集成与发布验收

- 按[开发与测试](../development/testing.md)使用合成数据做定向测试、严格架构守护和分目录回归。复核 15 个随附插件、4 个独立官方插件及第三方样例，逐项留存成功、停用或故障证据。
- 窗口验收另用默认 WSe₂ 数据核对 25 帧切换与导出，E 轴按索引处理。按[构建与发布](../development/releasing.md)检查版本、签名、[插件发布预检](../../scripts/validation/verify_v2_plugin_release.py)、CPU 与 NVIDIA 冻结包及断网首启。人工和发行包验收须另记实际结果。
