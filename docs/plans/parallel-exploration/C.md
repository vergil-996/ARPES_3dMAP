# C · 科研计算与科研扩展点

[并行探索计划](../bandscope-parallel-exploration.md)的首轮证据附件，基线为 main `7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，源码 2.2.2（`bandscope/app_metadata.py:11`）。[同题材料](C-task.md)单列，向受测者仅发原文和统一初态。

**结论**　科研作者已经可以自己编排只读数组、算法、后台任务和派生页。现成度最高的是读取器、同形去噪、路径采样以及自建页。最先要解决的是下游究竟消费了哪一份数据。实测同一张带源二维结果页，默认导出得到目标二维图，显式选页面范围却成功写出了三维母体。依赖这条路径的拟合、能带追踪、自动报告都可能拿错输入。应先修正并验证输入和结果的交接，再增加算法。

## 怎样复核

- 下文路径相对仓库根。表内 `B/` 代表 `bandscope/builtin/`，`K/` 代表 `bandscope/kernel/`，`P/` 代表 `bandscope/contracts/`。**静态**指本基线源码或已有断言，未把测试存在记为本轮通过。**实测**指下述独立合成探测。**推断**和**建议**均待验证。
- 判断开放性要同时看公开契约和代理。普通插件经 `PluginContext.get_service` 或 `ctx.extensions` 调用。核心代理默认只放行协议和少量增补方法，部分方法还限定当前提供者（`P/plugin.py:325–379,483–497`，`K/lifecycle.py:1161–1166,1191–1216,1529–1568`）。能注册、能直接调用贡献、宿主有完整业务入口、结果可供下游使用，是四个独立判断。
- **实测环境**　Windows 仓库虚拟环境，`python -B -X utf8 -` 内存脚本，离屏 Qt，先加载 `tests` 触发 `tests/support/environment.py:17–54` 隔离。外层进程用 `TemporaryDirectory(dir=.local/outputs)` 为各次子进程单独设置三个临时变量，核对 `tempfile.gettempdir()`，子进程退出后清理并检查根目录。无用户数据、模型、真实窗口、GPU 或安装包验收。未跑整套回归。
- **复现基座**　沿用 `tests/integration/test_stage4c_extensibility.py:78–124,161–220` 的合成文件及激活方式。形状 `(5,6,7,2)`，反向 kx、非均匀 ky、两个常量帧 2 和 6。激活 shell、data、canvas、workspace、display_controls、crop_selection、slicing、spectral_analysis、export，按场景加 persistence。用测试夹具装入源和创建 home，普通测试插件持有自己的服务代理。结果页都设 `open_view=False, activate=False`。仅为检验**宿主内部适配**，直接驱动测试里的 `spec_p.runtime` 和内部 `ExportService.capture_page_snapshot`。其余页面、抓取、读曲线、导出、配方与选区操作经普通插件代理。内部观测入口不作为作者方案。

## 一、四个改变判断的复现实例

| 场景与实测 | 代码依据、反例和边界 | 影响与最小验收 |
| --- | --- | --- |
| **C-01　对上一页结果再分析或导出**。直接建带源 `builtin:generic_map2d`，x 为 1、2、3，y 为 0、1，`data` 为 3×2 全 7，提供 `xlabel/ylabel/value_label`。页型模型为 2×3 全 7，默认 NPZ 为 3×2 全 7。显式 `page_raw` 和 `displayed_current` 的 NPZ 都为 5×6×7，首值 2。外部 `labjson_all` 的 `page_raw` 同形、均值 2。声明只接 2D 的外部分析收到语义 `['2d']` 和 5×6×7、最大值 2 的输入。 | `B/workspace/service.py:3810–3874` 将源轴合入页语义。`B/data/service.py:2164–2229` 从源选帧、求和、切片和裁剪，未执行通用结果页模型。`B/spectral_analysis/analyses.py:205–234` 总抓 `page_raw`。`B/export/service.py:285–314,719–729,781–799,834–871` 显式范围或外部格式优先该抓取，抛异常才回退页型，默认内置格式可走专用载荷。外部导出器取自 `tests/integration/test_stage4d_export_persistence_updates_agent.py:90–111,126–130`。显示矩阵与存储轴序的转置本身不判错。 | **成功回执不证明输入正确**。建一个结果快照入口，核对维数、每轴坐标和数据来源，无法提供时明确拒绝。扩测有源和无源、路径切片、同形异值图、未挂载页及 3D 源被宣称支持 4D 的情形。核对写出文件内容，保留真正的源范围导出。 |
| **C-02　外部算法建页**。测试的 `lab_spec:mean_edc` 用 scale=3，建页成功且保存七个 6，页型读回仅一个 NaN，`read_curve_axes` 返回 `context_unavailable`。改为 5 后重算成功，仍只读到一个 NaN，默认 NPZ 的 x 和强度也各一个 NaN。另一贡献返回 3×2 全 7 及 `value_label`，建图被拒 `invalid_params`。 | `B/spectral_analysis/analyses.py:246–317,389–417` 写 `base_curve.x/y/x_label`，二维适配丢掉值名。`common.py:348–374,457–495` 读 `x_data/y_data/xlabel`，缺两键时长度检查仍可能通过，图必须有值名。见同目录 `contexts.py:938–954`、`providers.py:297–314,1923–1954`。已有 4C 测试 268–292 行只查参数中的 y。对照 C-01 直接建图成功，`plugins/integral_demo/analysis.py:137–154` 也使用正确曲线字段。 | 影响目录转接，不能泛化为普通插件无法生成曲线。复用统一建页转换和校验，在首次与重算后逐点比对原结果、页型、二次分析、导出。拒绝缺字段、错误形状和全缺失的伪成功，同时允许带明确缺测状态的局部空点。 |
| **C-03　重算与配方恢复**。相同 scale=200，首次 `invalid_params`，对已建曲线重算却 `ok`，写入首个 y=400。用 `save_recipe(page_id=结果页)` 在同一工作区重开，两页恢复成功。新结果页的父 ID 已更新，嵌套的 `external_analysis.source_page_id` 仍指原父页。 | 测试参数上限 100。对比 `B/spectral_analysis/analyses.py:185–229,248–255,341–388`，重算优先嵌套旧 ID，重新抓当前选区和句柄，未同样校验参数、版本、适用性。记录未封存选区和数据代次。`B/persistence/service.py:533–542,578–588,1814–1832` 有父页、曲线裁剪引用的重映射先例。 | **推断** 原页仍在可能重算错误父页，干净重开可能找不到来源。未实测这两种后续计算。统一首次与重算前置校验。重开后改变旧父帧、删除旧父、换提供者版本分别复算，必须引用新父或明确阻断。区分复现旧条件和跟随当前选区。 |
| **C-04　甲插件读框，乙入口改框，甲再写**。单独新开带视图的 home，服务 add 后 revision=3，能窗 [−1.5,−0.5]。用 `builtin.crop_selection:update_selection` 改成 [−1.7,−0.1]，服务再读确已变化，revision 仍为 3，`committed` 事件累计仍为 1。随后用旧 3 经服务更新到 [−2,0] 成功，revision=4，事件累计 2。 | `B/crop_selection/service.py:75–90,202–238,266–341` 以本地值和创建计数取大，服务写入有递增和事件。`entry.py:301–314` 命令直达 `manager.py:3020–3051`，见 `bandscope/core/page_selections.py:189–231`。同一服务内的连续提交有冲突保护，见 `tests/integration/test_stage4b_extensibility.py:191–230`。仅实测同页同编号的修改。 | 只按修订号缓存拟合或防止覆盖会失效。让所有正式写入共用递增和通知，预览分开。交错测移动、删除、切换、重映射和延迟任务回写。修复前重新核对页、选区实例、几何与轴。 |

### 交叉复核

[A 组 P1、P2、P4 与扩展清单](A.md)独立复现了命令改框后旧修订仍可写，以及加权路径页、积分页的源快照与画布数值不同。A 确认外部能谱贡献可列出，未找到面向插件的整套重算入口。C-02、C-03 进一步说明，即使接通内部入口，仍需先修结果转接、校验和父页引用。路径页直接建页能传采样器，现有生成命令会漏传。外部读取器经多组接口可用，常规加载命令可能只在内层报错。[联合核查第 1–3 节](checks.md)把取数风险扩展到无源曲线遇活动源和有源 EDC，另证实分组寻峰未排除掩膜中心、逐帧裁空和离散选层偏差，以及积分示例回退时轴序不合。验收应分别检查对象身份、有效点集合和维序。方阵也要用非对称值，不能对所有页面统一转置。

## 二、作者今天可以怎么组合

下表为**静态核对**。标为“可调用”的增补方法依赖本版代理和实际提供者。面向替代核心服务时需探测能力。未找到公开入口的判断限于已核对的服务、命令、目录和实现。

| 环节 | 作者可以直接使用 | 限制、反例与验证建议 |
| --- | --- | --- |
| 仪器文件、多数据集 | `ext.data_readers` 贡献探测、列组、读取。代理额外放行 `core.data.probe_file/list_datasets/load_datasets/source_provenance/reopen_source_from_provenance` 等。按键逐组报告成功、失败和取消。枚举源用 `core.workspace.list_sources`，数据服务同名方法限 workspace。见 `B/data/readers.py:77–141,261–298`、`service.py:611–727` 及上文代理。 | 3D/4D 读取转 float32，检查 X/Y/E 顺序与扫描轴来源。过滤器可列新后缀，但 `B/data/ui_controller.py:886,985–1002,1056–1094` 到 `service.py:128–142,477–498` 的常规准备路径仍限 NPZ/MAT。用同一自定义文件对照代理加载、文件对话框和拖放。多组加载不保证多文件分析批次。 |
| 坐标与定标 | `core.data.list_axes`、`DataSnapshot.axes/scan` 与选区服务给出坐标依据。可贡献 `ext.calibration_solvers`，或自行求解后用 `core.shell.execute_command` 调 `builtin.data.apply_calibration`，带目标源和 `expected_data_generation`，走校验、选区重映射、失败回滚。见 `B/data/entry.py:60–65,358–384`、`service.py:1111–1216`。 | `B/calibration/solvers.py:100–140,180–252` 的候选代次和目标轴来源可能不同，`runtime.py:1286–1312` 的候选包装只找到内部调用证据。4C 测试 309–335 行覆盖同源冲突。再测 A 活跃、B 定标期间 B 改代次，拒绝旧候选。索引轴不得当作 eV 或 fs，检查 `B/data/model.py:62–73,113–122` 与 `B/spectral_analysis/contexts.py:224–250` 的默认标签。 |
| 原始、预处理和切片 | 整源未变换强度需 `capture_view_data(page_id=…, scope="source_raw", include_source_transforms=False)`。默认三口径都会尝试 `ext.source_transforms`。页面去噪另有 `builtin.denoise.pipeline` 的 `set_pipeline/apply_async/execution_record`，可把 `ext.denoise_methods` 与内置步骤串联。路径页参数 `sampler_id/sampler_params` 可接 `ext.path_samplers`。见 `B/data/service.py:1821–1908,2164–2199`、`B/denoise/entry.py:327–334`、`pipeline.py:1073,1391,1695,1866–1908`、`catalog.py:518–585,802–883`、`B/slicing/path_pages.py:625–643`。 | 同形去噪不能承担降维拟合。源级异常可被跳过，变形数组在页范围可能退回原值却保留变换 ID（`B/data/service.py:2181–2190,2263–2269`，推断）。核对失败记录和值。路径采样已有反向轴、非均匀轴、跨帧、错形拒绝用例（4C 测试 223–266 行），未据此认定所有菜单已支持选择提供者。 |
| 任务、分块与 GPU | `core.compute.submit_task` 接收函数、输入、参数、所有者、单个数据代次、超时、重任务标志和完成回调。句柄支持取消和取回。X/Y/E 可惰性分块带重叠，保留全扫描轴。可查 `active_backend/is_cuda_available`。见 `P/services.py:609–635`、`P/compute.py:14–48`、`B/data/blocks.py:44–62,95–126`、`compute_service.py:399–457,560–666,719–759,940–956`。 | 内存数组分块不保证磁盘流式读取。默认上限包括体 512 MiB、曲线 20 万点、组 12 条、图 400 万格。超时不保证线程立即退出。代理未放行内部 `execute_job`，不能推定作者函数自动 CUDA 化。内部回退见 `bandscope/processing/compute_backends.py:385–444,638–657`。先测取消、第二源换代和批次内存，再考虑开放有输入约束的加速算子。 |
| 结果、选区和复用 | `core.workspace.create_page` 可建单曲线、同轴曲线组、二维图及自有 `ext.page_types`。`builtin.spectral_analysis.curve_pages.read_curve_axes` 能读支持的曲线；已挂载并渲染时可查 `core.canvas.capture_view_snapshot`。选区用 `builtin.crop_selection.service.get_selection_snapshot`。3/4D 走 `register_derived_volume(NumericVolumeResult)` 写新 NPZ、复查、打开独立源。见 `B/spectral_analysis/curve_pages.py:748–799,828–860`、`B/canvas/service.py:4116–4124`、`B/data/service.py:2293–2368`。 | 选区列表有多框，顶层 bounds/mask 只取活动框或首框，mask 可能空。未挂载时不能依赖画布。内部 `core.export.capture_page_snapshot` 未放行。`B/data/volumes.py:114–130,283–317,322–346` 写 float32 和来源，T 标为 custom。回读比较轴角色、单位、扫描类型和缺测，避免只查形状。 |

### 从谱线到能带的两条流程

1. **路径谱 → 拟合 → 分支追踪**。经工作区建路径页，选采样器，取已核实的二维谱与轴。固定业务命令有 EDC、切片 DOS、能量 DOS、二阶导、曲线对数和复制粘贴（`B/spectral_analysis/entry.py:82–89,644–676`）。对多条动量分布曲线逐能量拟合时，作者可以在后台实现线型、背景、权重、失败判据及跨切片匹配，主线程校验输入后建原谱、拟合、残差共轴页，轨迹和误差另存自有页。已有抓取、后台调度、回主线程示范见 `plugins/integral_demo/entry.py:267–285,329–355,398–403,458–478`。已有三线测试 `tests/builtin/test_spectral_analysis_plugin.py:1592–1620` 用预制数组，证明可承载。未找到统一的谱峰拟合器、协方差输出或分支追踪服务。
2. **双区时间分辨峰差 → 缺测标记 → 重做**。按同题材料从未变换四维源读取完整物理坐标，锁定两区、能窗和基准，作者计算后保留逐帧双峰、质量标志和相对量。工作区可用自有页同时表达表格、断线、参数和导出，冻结通用页不会自动获得这套重算语义。**实测**独立按合成定义构造数组，float64 与转 float32 均逐帧复核了参考峰位，150 fs 的 A 区为常数。没有实测 Agent/MCP 或成品页面。题面精度按生成数据理解，实际加载可转换精度。

**容易误判的替代方案**　`B/agent/operations.py:992–1059,1332–1384` 有投影极值、分组与半高摘要。按索引位置标识无法保证移动峰身份，半高以上首末点可横跨双峰。`B/spectral_analysis/common.py:568–618` 的二阶导可作候选提示。建议用非均匀降序轴、双峰靠近、强弱交换和中间缺帧同时考查定位误差、分支错配、无解率与残差，不把最亮点连线认作能带真值。

**可注册但业务链不完整**　`ext.spectral_analyses` 有元数据筛选和目录执行，但 `B/spectral_analysis/entry.py:589–598,644–676` 注册的是曲线服务和固定命令。检索 `discover_external_analyses/run_external_analysis/recompute_external_analysis` 只见 `runtime.py:2063–2116` 与 4C 测试，未找到对外统一执行入口。目录内 `analyses.py:145–155,221–234` 直接调用句柄，传入 compute 不保证异步。普通作者可自定义拟合模型扩展点，经 `ctx.extensions.list/resolve/invoke` 组合贡献（`K/registry.py:800–824,882–947`，[插件开发](../../development/plugins.md)的双工程示例），需自己组织请求、科学校验、取消和登记。优先修现有适配和服务接入。

## 三、批处理、复现与候选方向

**静态与待证反例**

- 多源差谱可由作者逐源取数组，检查轴方向、单位、网格对齐后提交任务。现有单代次无法同时描述第二源、两组选区和预处理修订。配方以目标及祖先等页面组织，节点主要引用单父页，结果摘要只含有限信息，参数可以自带数据（`B/persistence/service.py:772–815,1088–1169`）。多源关联、逐项失败和断点重试目前应由作者记录。试验中途换 B 源、取消再恢复、仅第二源缺失，旧结果不得冒充新结果。
- 读取来源保存了读取参数和版本，但 `B/data/readers.py:49–74,478–529` 轴签名只取长度、端点等，`B/data/service.py:739–772,792–817` 与 `B/persistence/service.py:1566–1609,2357–2368` 的复用比较未见完整参数和版本。**推断** 同文件同键、增益不同或内点坐标变动可能串用。用增益 1 与 2 的热、冷重开对比数值。已有 4D 集成测试 317–345 行只覆盖数据集键区分。
- 批次内存值得单独核对。`B/data/compute_service.py:329–342,462,655,889–905` 有任务表强引用和活动集合移除，未见逐项清理终态表。**推断** 长会话可能保留结果或回调。用小数组弱引用比较任务真正退出、调用方释放、服务关闭三个阶段，未实测内存泄漏。

**一手对照，均为文档证据**　以下建议不要求新增依赖。

| 参照 | 可借鉴及适用边界 |
| --- | --- |
| [ERLabPy 3.25.0 交互拟合](https://erlabpy.readthedocs.io/en/v3.25.0/user-guide/interactive/misc-tools.html) | EDC 堆栈可指定参数传递方式、保存结果、生成代码并重开。可分别保存观测值、模型参数和可重做条件。模型序列化并非总能恢复，先保留可读结果。 |
| [Mantid 6.1 PlotPeakByLogValue v1](https://docs.mantidproject.org/v6.1.0/algorithms/PlotPeakByLogValue-v1.html) | 区分相同初值与沿用上一拟合，按谱返回参数和误差表。顺序依赖应写入批次记录，失败后的初值策略也需明确。逐条拟合仍需另做分支归属。 |
| [xarray 2024.07 apply_ufunc](https://docs.xarray.dev/en/v2024.07.0/generated/xarray.apply_ufunc.html) | 声明输入和输出核心维，按标签严格对齐其余维。可借鉴“拟合保持完整能量维，按延迟或位置分块”。严格索引匹配尚不能替代物理单位和定标检查。 |

**建议次序**　① 先用 C-01 至 C-04 的反例锁定正确性，数据、页型、导出、选区和持久化提供者分别负责，涉及公共代理由集成方统一协调。② 在已有能谱目录上提供按页发现、预检、后台执行和重算的受控入口，复用统一结果转换。先验收第三方只经公开入口完成“曲线 → 二次分析 → 导出 → 重开”。③ 由两个独立插件先试用带单位、参数误差、状态、残差引用及分支 ID 的结果表和多输入执行记录。以双区时间序列和双峰交叉为不同消费者，能稳定交换后再判断是否固化拟合模型、特征提取器及追踪器接口。暂不据此引入通用工作流引擎或替换计算核心。
