# 目录与模块地图

Agent 化的当前目标与阶段分工见 [BandScope Agent 总体实施计划](../plans/agent-dual-mode.md)；早期目标架构见 [Agent 设计](agent-integration.md)与[分阶段实施计划](../plans/agent-roadmap.md)。

## Agent 与外部工具

- `bandscope/agent/` 的 `tools` 声明工具及参数约束（含版本、交互标记、操作类别与所需授权）并通过唯一入口 `toolset` 按工作模式、内置 Skill、一次性计算与已加载插件动作生成工具清单，`policy` 判定三档确认策略（每次询问／自动授权／始终允许）、操作类别与强制确认，`task_state` 定义十态任务状态、任务记录、验收条件与进展判定，`prompts` 按共同规则、工作模式、内置 Skill、普通 Skill、任务摘要和工具清单组装提示词，`skills` 解析、校验并原子保存用户 Skill（`SKILL.md`），`deepseek` 处理流式模型请求、模型列表、工具循环和上下文压缩，`credentials` 通过 Windows 凭据管理器读写多个提供商配置，`sessions` 负责会话模型、落盘、可重放历史与旧会话兼容，`export` 把单个会话脱敏、截断后组装成可发送的压缩包（纯标准库，不读凭据与设置），`mcp` 处理 MCP 协议，`grants` 定义五类相互独立的授权（编辑草稿、合成测试、真实运行、对外发送、写入目录）及其检查，`runs` 记录一次运行的步骤编号、参数摘要、产物与失败原因，`tasks` 登记可查询、可停止、可超时回收的长任务，`worker_output` 是受限进程结果文件进入宿主的唯一检查口，`sandbox` 把解释器与数值依赖复制到一次性目录，只授予临时 AppContainer 对副本的读取和执行权限，并在 Job Object（内存、进程数、期限）里启动一个受限进程。十五者不导入 Qt。
- `bandscope/app/agent_operations.py` 按窗口和授权范围解析来源、逐项检查授权与确认策略、校验版本、去重、调用分析与导出服务，并为每一步写入执行记录；`set_policy` 只切确认档位，`set_context`／`set_handlers` 按工作模式与用户选择更新工具清单和执行入口，`lock_to_analysis` 把配对 MCP 限定为处理分析与已加载插件动作。`bandscope/app/agent_task_controller.py`（不导入 Qt）是窗口级任务控制器：每窗口一次调度一个前台任务，管理模型请求与工具执行、分段接续、目标验收、计划版本、澄清与路径选择卡、Skill 预览、暂停／停止／重启恢复、制作与一次性计算入口。`bandscope/app/agent_projects.py` 是制作工具与插件卡片的宿主门面，绑定工程与内容摘要，负责静态检查、受限进程合成自测、窗口内试用、安装／导出／查看源码等用户操作和已加载插件动作门面；`agent_oneshot.py` 在经验证的受限进程里执行一次性数值计算，读取授权曲线、页面或限定范围体数据并校验输出，隔离不可用时如实返回不可用且不降级，不创建插件工程或 Skill。`bandscope/app/plugin_results.py` 把校验过的算法输出登记成对应种类的结果页；`plugin_result_pages.py`（零 Qt）校验曲线组与二维快照并给出上下文与导出载荷；`agent_volume.py` 按声明的轴分块执行体积算法、估算资源、装配并选择扫描帧与参考帧；`volume_source.py` 按数据源自己的轴角色给出授权体积；`volume_results.py` 把体积结果另存为新 NPZ（临时文件、读回核对、不覆盖提交）并打开成独立数据源。`bandscope/exporting/plugin_result_figures.py` 画曲线组与二维结果的出版图和预览图。

- `bandscope/app/agent_session_host.py` 是窗口级调度器：为每个会话分配独立的任务控制器，持有共享的模型配置、工程宿主、MCP 桥、配对表、后台作业调度器与冲突协调器，按会话关闭或统一关闭。`agent_jobs.py`（不导入 Qt）提供后台作业的提交、取消、超时、重作业并发与内存估算排队，结果只经界面线程取回。`agent_conflicts.py`（不导入 Qt）在两个会话同时操作时判定放行、分叉独立页面、暂停并询问、改名、询问或另存草稿。`agent_target.py` 定义会话处理对象与任务依据（来源、页面、选区、帧、时间范围与状态摘要）及其失效处理。`agent_analysis.py` 把只读测量拆成界面线程取数、后台计算与界面线程登记三段。`bandscope/agent/intent.py`（不导入 Qt）判定用户输入是叫停、暂停、只取消一步、引文、反问、澄清还是普通文本，并提供空白视图请求、同意与否定答复判定。`bandscope/app/axis_slice_operations.py` 冻结来源并按轴生成切片规格，供内置切片与插件接口 7 的三向切片共用。
`bandscope/app/agent_worker.py` 是宿主一侧：按页面声明读取二维输入、核对绑定轴的参数单位、写入工作目录、启动受限进程、用 `worker_output` 校验结果并读回曲线；`isolation_passed()` 只认与当前环境完全相同的 verdict。`bandscope/app/mcp_bridge.py` 通过本地 IPC 连接窗口与 stdio 子进程，`start.py --agent-mcp` 在加载 GUI 前分流。
- `bandscope/rendering/agent_plot.py` 从页面数据生成无窗口内容的图片，处理分层、指点、叠框、局部放大与坐标回映。`AgentSession` 按工具授权级别管理图片发送，维护图像引用并限制每张图只发送一次。两种传输只在发出时组装图片块。识图实测入口为 `scripts/validation/verify_agent_vision.py` 和 `scripts/validation/verify_agent_mcp_vision.py`。
- `bandscope/app/agent_workspace.py` 对接页面、视图和结果创建，`agent_controls.py` 处理科学参数和物理坐标，`agent_widgets.py` 枚举当前窗口允许操作的 Qt 控件、插件分析入口与画布手势。相关测试见 `tests/integration/test_agent_controls.py`。
- `bandscope/agent/recovery.py` 校验整批调用编号，按调用返回纠错信息并限制重试。`bandscope/app/agent_memory.py` 只在同一对话的内存中保存有限的几何描述、版本依据和已写入结果标识。
- `bandscope/app/agent_analysis.py` 绑定来源、管理临时结果及确认提交，`bandscope/processing/scientific_analysis.py` 在工作线程按实际范围试算。页面登记复用 `analysis_operations.register_analysis_page`。测试样例在 `tests/support/agent_science.py`，本地验收与可选模型对照见[开发与测试](../development/testing.md#agent-与-mcp)。
- `bandscope/ui/agent_dialog.py` 是绑定 `TaskController` 的三栏对话窗口（左侧会话历史、中间对话与输入、右侧可折叠的工具调用历史），输入区包含工作模式与数据源气泡、Skill 气泡与斜杠候选、模型／思考强度／授权等级下拉、暂停与发送／停止按钮、上下文占用环，并只渲染控制器事件和卡片，不保存业务状态；`agent_cards.py` 渲染需求卡、计划卡、目标进度卡、插件卡、Skill 预览卡、选择卡与权限确认卡；`agent_config.py` 是窗口级配置（提供商、限制、导出目录、会话与 Skill 存储）；`agent_settings.py` 是并入总设置窗口的 Agent 设置页（模型与授权、外部 MCP、Skill 页）；`agent_common.py` 是共用的小控件与提示文案；`agent_export_dialog.py` 是导出单个会话前的预览与确认；`agent_pet.py` 是窗口收起后的悬浮灯珠（最小化折叠、球心状态灯、倾斜的上下文环、悬停上浮与按下下沉、拖动与右键隐藏）和顶部栏上的同款状态标记。主窗口提供入口、窗口级配置和关闭清理。操作说明见[助手与 MCP](../development/agent.md)。

## 主程序

| 位置 | 职责与现有模块 |
|---|---|
| `bandscope/app/` | `startup` 启动；`refactored_app` 主窗口与总协调；`source_workspace` 多数据源会话的换入换出、新增 / 切换 / 关闭、源级轴重设事务及 Kx/Ky 与能量定标后的同源 core 替换和页面几何映射；`time_interval_integration` 逐页物理扫描区间、双端控件绑定与当前视图扫描求和；`view_recipe_integration` 复现文件预检与恢复；`blender_recipe_integration` Blender 多来源配方合并与整体恢复；`crop_integration` 多选区裁剪接入；`edc_integration` 选区 EDC 的桌面薄适配层与结果页时间区间重算（计算与登记分别在 `processing/edc_operation` 与 `app/analysis_operations`）；`analysis_operations` 面向程序调用、桌面入口与 MCP 适配器的统一分析入口（首期选区 EDC：目标解析、按源只读来源快照、按归属登记结果页）；`result_export_operations` 无弹窗定向 1D 导出入口（复用同一套目标寻址与只读来源视图，按 `source_id`/`page_id` 导出数据文件与出版图，稳定错误码与 JSON 摘要）；`path_slice_integration` 折线路径选点、建页与来源冻结；`qt_bootstrap` Qt 配置 |
| `bandscope/core/` | `analyzer_core` 数据加载；`source_session` 数据源会话与页面归属；`axis_assignment` 源级原始维度、坐标候选与扫描类型分配；`axis_mapping` 坐标映射；`axis_units` 坐标单位约定与诚实轴标签（时间轴缺省 fs）；`result_1d` 零 Qt 的 1D 曲线结果规范模型（曲线值对象、唯一标签／升序／翻转判据、数据与出版载荷组装）；`data_trans` 格式转换；`data_scope` 数据域；`crop_model` 裁剪模型；`page_selections` 按页保存的框选条目与活动编号（纯数据，不依赖 Qt）；`path_slice` 路径节点、分段参数与选择状态；`display_style` 独立／兼容显示样式、完整强度范围、可编辑不透明度点列与页面质量契约；`opacity_curve` 有序点列、PCHIP／直线曲段系数、垂直阶跃与精确拆分；`view_recipe` schema 6 复现文件与旧版迁移；`blender_recipe` Blender 配套配置、来源分组与显示覆写契约 |
| `bandscope/processing/` | `compute_backends` 计算后端；`denoise_config` 参数；`denoise_engines` 去噪算法；`display_transfer`／`gpu_display` CPU 参考与 CUDA 颜色／透明度映射；`local_enhancement` 后台统计缓存与区域通道；`edc` 选区物理坐标到绝对 X／Y／E 索引的换算、ROI 交集与逐选区 XY 强度积分；`edc_operation` 零 Qt 的选区 EDC 操作：来源掩膜、轴裁剪重放、逐框积分、结果与稳定错误码契约、JSON 摘要；`momentum_calibration` 基于零基逻辑两点的 Kx/Ky 统一距离定标、可选 K0 同步归零及 `set_momentum_zero` 仅平移当前轴；`energy_calibration` 以 E1–E2 为目标间距、可选 E0 同步归零（未选时沿用 E1）及 `set_energy_zero` 仅平移当前非均匀或均匀能量轴，结果只读；`path_slice` 动量标定、双线性取样、增厚平均与分段原始强度缓存 |
| `bandscope/rendering/` | `render_core` 显示及体渲染；`refresh_pipeline` 刷新、任务和缓存失效协调；`path_slice` 分段 E–k 绘制、标注、色条与 k 视口；`volume_intro` 入场叠加层（立方体／点精灵、与体渲染同色带） |
| `bandscope/ui/` | 控制页面、`settings_dialog` 分级应用设置（含 Agent 页）、`axis_assignment_dialog` 原始维度、扫描类型、扫描滑块与 Kx/Ky、能量两点定标入口、`momentum_calibration_dialog` XY 切片两点选择、图上 K0 零点选点、距离校验及定标／仅零点应用／保存信号、`energy_calibration_dialog` 默认 XZ／可切 YZ、垂直翻转、E1/E2 水平虚线与图外拖动手柄、图上 E0 零点选线、目标能量间距定标／仅零点应用／保存信号；两种定标窗口的切片均通过 `CalibrationSliceSlider` 复用 `DualRangeSlider` 的黑白双端、整体拖动与合拢锁徽章，不显示长度输入框，figure 只含一个 axes 且不添加 colorbar；`levels_controls` 累计直方图与输入／输出色阶控件、`colormap_selector` 输出色带标题行与带渐变色样的可滚动菜单、`opacity_controls` 可编辑不透明度控制点曲线、底轨加点与插值开关兼容接入、`opacity_interpolation_switch` 扭曲三角函数曲线／三段折线图标、纵深导槽与切换动画、相机与裁剪控件、画布工具条与 `rotation_dial` 旋转旋钮、`floating_layer` 画布浮窗让位规则、数值滚轮、扫描区间、路径选段底条、数据源切换器、结果工作区、`day_night_switch` 昼夜动画开关、深浅主题、弹层与提示 |
| `bandscope/exporting/` | `publication_models` 数据契约（`axis_label` 由 `core.axis_units` 重导出）；`publication_export` 快照；`tabular_export` 零 Qt 的 `.mat`/`.npz`/`.csv`/`.txt` 原子写出与显式主坐标键；`publication_renderers` 出图；`publication_dialog` 图片导出交互；`calibrated_source` 定标后完整数据体、坐标与扫描元数据的 NPZ／MAT 导出；`blender_scene` 纯数据转换；`blender_materials` 八种薄板材质注册表与参数校验；`blender_volume` 两种数据体外观、体积系数与参数契约；`blender_texts` 十种文本样式、字体资源与统一字高契约；`blender_project` schema 13 工程契约与回读（兼容 schema 7–12）；`blender_batch` 跨源精确冻结；`blender_export`／`blender_jobs` 外部进程及导出／更新事务；`blender_script` Blender 独立场景、八材质节点、十种文本、数据体混合材质、三组灯光与检查；`blender_panel`／`blender_project_dialog` 独立导出与编辑界面 |
| `bandscope/extensions/` | `api` 插件协议与 API 1/2/3/5/6（`PluginHostV6` 动作声明、数值任务、块读取、输出校验）；`ui` 公共界面组件；`compat` 统一版本与能力兼容判定；`plugin_manager` 安装加载与实例交接；`sandbox` 核对可信源码修订（只读检查与快照，不导入插件）；`plugin_host` 宿主接入（跨版本宿主桥接、动作分派、数值任务、块读取与同一 ID 实例替换）；`analysis_host` 分析任务协调；`derived_host` 派生结果协调；`volume_intro` 入场目标体素抽样与场景坐标换算；`projects` 插件工程存储（可编辑源码、修订快照、基线冲突与外部文件夹导入，不导入 Python）；`packaging` 共享打包／导出／安装服务（白名单、固定条目时间、重开验包、补丁版本提升）；`trial` 当前窗口内的插件试用及已安装实例临时替换与恢复；`api_reference` 随应用分发的离线插件 API 参考；`trust` 签名与来源验证；`plugin_dialog` 两页插件管理界面（已安装、官方插件，含打开制作目录／从文件夹导入与源码／存放位置关联）；`plugin_settings_dialog` 单个插件的设置对话框 |
| `bandscope/updates/` | `update_service` 网络及安装包校验；`update_controller` 更新交互；`update_settings_dialog` 更新源与账号设置草稿；`sources` 更新源抽象；`matelab_source` MatElab 更新源 |
| `bandscope/app_metadata.py` | 应用名称、版本、构建类型与更新元信息 |

本轮保留原有实现和主要模块名。导出对话框与插件管理面板跟随各自功能模块；其余通用控件放 `ui`。主窗口仍负责跨模块集成，进一步拆分另开任务。

```mermaid
flowchart LR
  Entry[start.py] --> App[app：启动与协调]
  App --> Core[core / processing]
  App --> UI[ui / rendering]
  App --> Export[exporting]
  App --> Updates[updates]
  App --> Host[extensions：管理与宿主适配]
  Host --> API[extensions.api / extensions.ui]
  Plugin[plugins/插件名] --> API
```

这是职责图，现有实现仍存在渲染引用主题、计算后端引用刷新类型等跨目录依赖。迁移不强行改变这些关系。

## 新内容放置规则

| 内容 | 放置位置 |
|---|---|
| 可选功能插件 | `plugins/<id>/`，保持一个插件一个目录 |
| 模块自动化测试 | `tests/<对应模块>/` |
| 主窗口及跨模块测试 | `tests/integration/` |
| 插件业务测试 | `tests/plugins/<id>/` |
| 测试数据构造器、替身 | `tests/support/` |
| 发版、签名、插件构建脚本 | `scripts/release/` |
| 真实窗口与视觉验收脚本 | `scripts/validation/`；Kx/Ky 与能量定标分别使用 `verify_momentum_calibration.py`、`verify_energy_calibration.py` |
| 临时问题的可复用诊断工具 | `scripts/diagnostics/` |
| PyInstaller / Windows 安装器 | `packaging/pyinstaller/` / `packaging/windows/` |
| 应用静态资源 | `assets/` |
| 正在实施的设计 | `docs/plans/` |
| 未完成工作的交接 | `docs/handoffs/` |
| 已结束的设计与历史记录 | `docs/archive/<主题>/`，附件一起归档 |
| 本机实验数据、输出、日志 | `.local/data/`、`.local/outputs/`、`.local/logs/` |
| 本机维护说明 | `.local/maintainer/`，不提交 |

根目录 `plugin_api.py`、`theme.py`、`ui_controls.py` 是兼容导入，和新路径指向同一个模块对象，不保留第二份实现。新代码不再使用这些旧路径。

## 并行工作的接入边界

功能任务可以独立修改其业务模块、测试和说明；主窗口、公开插件 API、依赖、打包配置与 CI 属于共享文件，由集成任务统筹。插件无需通过修改主窗口来注册具体业务功能；已有 API 不足时，先约定宿主能力，再分头实现。
