# I　独立架构审查与遗漏探索

[分工计划](../bandscope-parallel-exploration.md) · [先验题面 I2](I-independent.md) · 首轮 I1/I2 证据附件

基线 `main 7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，应用 2.2.2。先冻结题面，再分查源码。未看其他组报告，以下是独立候选遗漏，尚不能认定哪一组漏报。I3 留待指定证据后追加，保留原判断。

**优先裁决**　先处理三种可能静默改变科研结果的情况（下表 1–3），以及常驻调度器持有已结束任务（5）。其次用失败注入核实插件换版和写文件后的真实状态。1D 已有接入实例，先明确可依赖的范围。扩大接口前宜先证明缺的是能力、权限、说明还是验收证据。

## 1　合成探测与反例

**实测**指本轮 Python 3.12.10 进程内调用当前源码。使用 `.venv/Scripts/python.exe -B -`、`tests` 的隔离环境和一次性标准输入，外层为每次创建独立 `.local/outputs/i-review-…` 临时目录，子进程核对三项临时变量所指的实际路径，退出后清理并复查根目录。只用合成数组、临时空工作区与替身，未改测试。下表给出重建输入和断言。**静态**表示读过对应分支和测试，未运行该完整流程。**待验**表示结果依赖外部条件或具体时序。文内路径从仓库根算起，行号对应上述基线。

| 编号与题面 | 可复核的实测结果 | 影响、适用范围与下一步 |
|---|---|---|
| 1　R3，同文件不同读取参数 | 在真实 `DataService` 注入最小读取器目录替身。文件内容为 `synthetic`，读取器 `lab:scan` 1.0、键 A，返回 `[[1,2],[10,20]] × gain` 沿 E 叠 3 层。依次用 `load_datasets` 读 gain 1、2，均值 8.25、16.5，源 ID 不同。用第二份来源记录调用 `reopen_source_from_provenance`，返回第一源 ID。把第二源的 `_source_identity_record` 交给 `_resolve_recipe_sources` 也映到第一源，无错误。空服务单独重开第二份均值 16.5。 | 在已有源时可复用错误强度，即使原文件、轴与形状都正确。测到服务与配方解析层，未走完整 GUI 恢复。用同文件同键不同参数、相同参数不同键、空工作区三组对照，要求复原数据与来源一致。 |
| 2　R1/U1，独立掩膜随坐标变换 | 只替换 `operations._target` 返回固定页、源、修订。传 `MAP_2D`、`axes=(X,Y)`、无裁剪旋转的只读快照给 `prepare_numeric_view → compute_numeric_measurement(operation=stats)`。掩膜只置 `[0,1]`，应取 2。对 `[[1,2],[10,20]]` 得均值 10、计数 1，对 `[[1,2,3],[10,20,30]]` 得均值 11、计数 6。 | 前者换点，后者忽略掩膜。仅指数据与 mask 同形且掩膜独立表达有效区的非 scan 路径。已用 NaN 清除区外值时影响不同。需让数据与 mask 施加同一轴置换，不能对形状不符直接按全域统计。加正方形非对角、长方形、三维换轴和整域对照。 |
| 3　R1，画布与数据快照的轴序 | 用 1 中第一源，显式 `bind_page` 和 `bind_view`，显示状态 `slice_axis=E, slice_index=1`。按视图和页抓 `displayed_current` 返回上述矩阵与 X、Y 轴。按示例拼 inputs 并直接调用 `run_integral(axis=x)` 得 `[3,30]`，转置后得 `[11,22]`，后者等于原体沿 X 求和。 | 已证实服务与积分函数组合的差异。仅当画布未给 2D 且数据服务回退确实给 2D 才影响该示例，未实测从界面触发。非方阵还可能直接报长度不一致。先明确快照布局并在边界适配，保留已有数据服务按维取片的消费者。方阵不能靠 shape 猜方向。 |
| 4　R2/U1，倒序与并列峰 | 同 2 的测量入口，`profile` 沿 E，2×2 空间位置重复同一曲线。E 为 `[0,1,3,6]` meV，强度 `[0,5,5,NaN]`。同时倒转轴和数据，返回峰坐标从 1 变为 3。换成唯一峰 `[0,5,4,NaN]`，正逆均为 1。 | 若直接相减会凭空得到 2 meV。首个最大采样点是确定的规则，不能等同于物理峰漂移；先报告并列或峰位区间。轴无标定时只报通道，不能从选框单位推断能量单位。未测模型是否会误报。 |
| 5　R4，任务结束后的数组寿命 | `LocalComputeService(backend_mode="CPU", max_workers=1)` 顺序提交 8 次，输入各为 16384 个 float32，工作函数返回输入的副本。每次取结果，仅保留数组弱引用，删调用侧数组和句柄。等 `wait_for_owner_exit` 成功再 `gc.collect()`，16/16 仍存活，合计 1,048,576 字节。关闭、等线程结束并释放服务后为 0/16。 | 已证实独立数组存活，不能推断实际 RSS、GPU 代价或每种输入都深拷贝。常驻服务应仅持有尚未实际退出的任务，诊断历史单独保留有限摘要。须验证调用方仍持句柄时 `result()` 可用，旧代次仍被拒绝。 |
| 6　R4/P3，运行预览与排空 | 同一 CPU 服务，独立 owner。用 Event 阻塞已开始的任务，`active_tasks_for_owner` 抛 `AttributeError: 'function' object has no attribute 'value'`，放行后正常排空。提交 `estimated_output_bytes=-1` 报 `invalid_params`，随后分别等 50 ms、取消并等 50 ms，排空均为 False。正超限 `2**40` 得 failed，排空 True。 | 预览漏报与实际排空受阻是两个问题。未测真实更新被阻塞的时长。建议先校验再登记，或为每条提交失败路径作对称收尾。用上述三组再走插件管理器影响预览和重载。 |

### 代码定位与证据边界

1. **来源身份。** `bandscope/builtin/data/readers.py:49–74,477–530` 保存版本和读取参数，轴签名记录长度、单位、首末值等。其同目录 `service.py:729–797` 复用比较路径、读取器 ID、键、文件摘要、形状和轴签名，参数只进入重新读取。`bandscope/builtin/persistence/service.py:1242–1293,1573–1611,2354–2377` 另有已开源查找及按路径、读取器、键的本次载入缓存。只修一处仍可串用。优先共享读取身份比较，明确默认参数归一化、版本兼容和历史记录缺字段时的行为。读取器版本或中间轴值变化只是待验变体。普通换文件已有摘要防线，见 `tests/builtin/test_persistence_phase5.py:223–279`；不同键已有 `tests/integration/test_stage4a_extensibility.py:220–275`。
2. **坐标和掩膜。** `bandscope/builtin/agent/operations.py:383–408,425–427,1127–1140,1238–1249` 对数据转置或按角色换序，随后按新形状接受原 mask。参考 `tests/builtin/test_agent_evidence_and_review.py:122–142,226–273`，要额外核对选中点的物理位置和有效点数。
3. **布局。** `docs/development/plugins.md:262` 说明二维为 (ny,nx)，`bandscope/builtin/slicing/common.py:201–222` 与 `tests/builtin/test_slicing_axis.py:238–245` 有转置。另一条路径 `bandscope/builtin/data/service.py:2204–2229,2272–2288` 保留剩余维顺序，`tests/builtin/test_data_compute.py:422–442` 明确断言原切片。`plugins/integral_demo/entry.py:267–289,325–343` 与 `plugins/integral_demo/analysis.py:39–65,104–117` 解释差异。示例已有源与代次检查（`entry.py:403–475`），`analysis.py:145–167` 的曲线参数不足以单独重建帧、掩膜与处理链。未证实切焦点会误挂结果，示例也未承诺框选积分。
4. **峰的含义。** `bandscope/builtin/agent/operations.py:273–340,655–679,1332–1365,1467–1471` 用 `nanargmax`，半高范围取全部过阈点的两端。保留现有数值定义供旧调用，新增歧义说明前先核对轴证据和并列样本。单位与缺测对照见 `tests/builtin/test_agent_evidence_and_review.py:152–198,226–299`。
5. **引用归属。** `bandscope/builtin/data/compute_service.py:329–343,462,641–658,889–905,940–956,1184–1207` 中句柄持输入、工作函数、回调和结果，终态从 `_active_ids` 移除，`_tasks` 仍强持有。分块与历史引用需分查，`bandscope/contracts/data.py:47–54`、`bandscope/builtin/data/blocks.py:53–62,95–104` 有只读视图与分块路径。大源首块延迟未测。
6. **退出条件。** 同一 `compute_service.py:213–243,399–401,655–668,704–706,1063–1125` 读了方法的 `h.state.value`，且负数在登记后抛出的普通参数错误未进入资源超限收尾。`bandscope/kernel/plugin_manager.py:559–584` 跳过查询异常，可能漏掉唯一需确认的运行任务。真正切换另有 `bandscope/kernel/lifecycle.py:1900–1929` 排空，不能由预览推断强卸载。已有正超限及正常等待对照见 `tests/builtin/test_data_compute_tasks.py:176–201`、`tests/kernel/test_extension_catalog_lifecycle.py:346–438`。

## 2　插件作者与架构边界

### P1　独立判断与题面修正（静态）

- **自主缩放已有实例。** `plugins/edc_waterfall/waterfall_page.py:24,139,244,288–328,346–355,411–414` 自建视图控制器，使用 `bandscope.ui.curve_zoom_view.CurveZoomController`，绘制后捕获基线，失效时清空，销毁时释放。滚轮、拖动、设置、复位和监听有 `tests/plugins/edc_waterfall/test_waterfall_curve_zoom.py:43–80` 作直接控制器对照。
- **工具可命中有条件。** `bandscope/builtin/canvas/entry.py:98–123` 按 `1d/custom` 显示。该目录 `service.py:561–630,2544–2551,2643–2661` 依次找 surface、伴随控制器的 `curve_zoom_snapshot`，安装 `set_curve_zoom_listener`，转发 `set_curve_zoom_ratio` 和 `reset_curve_zoom`。`curve_zoom_toolbar.py:130–141,176–180,487–489,575–591,635–645` 按快照 available 启用，提交时重新取焦点，以纵轴除横轴换算，较小倍率为 1。只有读钩子也可能亮起，写回要单独验。比例、实际窗口、源绘图间距不可混用。
- **承诺范围。** `bandscope/contracts/canvas.py:386–450` 的控制器协议未列上述四钩子，`bandscope/kernel/lifecycle.py:1209,1541–1568` 区分服务提供者与普通调用方。作者实现能被官方工具发现的钩子，不等于其他插件可经代理任意控制当前画布。先补可选协议说明、读写能力判据与联测，避免为同一交互重建工具栏。该示例 `waterfall_page.py:340–345` 导出的视图状态不含缩放窗口，不能证明跨重建恢复。
- **题面校正。** `bandscope/builtin/workspace/service.py:2341–2352` 已打开页再次绑定会聚焦原视图。改以 `duplicate_page`（1424 起）创建独立副本，参考 `tests/builtin/test_workspace_service.py:570–604`。在真实外部页上依次测滚轮、官方倍率写入、切焦点、复位、重建，逐次读两页范围。仅有快照的自定义页和 2D 页作负对照。`tests/builtin/test_canvas_curve_zoom.py:390–464,571–600` 覆盖宿主转发、焦点与显示条件，和外部控制器单测相加仍不足以证明整链通过。

### P2/P3/R3　跨实例与兼容（静态，时序影响待验）

| 问题 | 证据与边界 | 最小反证或建议 |
|---|---|---|
| P2 标注服务换版，缓存方法是否失效 | `bandscope/kernel/registry.py:1251–1258,1325–1358,1507–1528` 调用时重新查服务。调用方失效与提供方更替不同，缓存方法可能指向新实现。`ctx.extensions.resolve` 的句柄则校验贡献记录身份（826–879）。参考 `tests/kernel/test_authority_rules.py:135–151`、`tests/kernel/test_extension_catalog_lifecycle.py:85–106`。 | 固定消费者，替换提供者，分别调旧方法、旧扩展句柄。区分提供者缺失、无交集和过期结果。若任务必须用同一算法版，任务证据需记录提供者身份。 |
| P2 停用时校验阶段是否也在排空范围 | `bandscope/kernel/registry.py:514–519,891–949` 在检查暂停后做输入校验，再登记在途调用，末次有效性检查后还有输出校验。与 `bandscope/kernel/lifecycle.py:1912–1929,2165–2186` 的等待范围存在潜在间隙。未实测竞争。 | 用两个 Event 分别卡输入和输出校验，重载后放行。核对旧 handler 实际调用次数和旧结果是否送达，不能只看最后的 stale 错误。 |
| P3 看到方法与获得权限 | `bandscope/contracts/services.py:479,560` 两处都有 `list_sources`。但 `bandscope/kernel/lifecycle.py:1066–1096,1161–1166,1529–1540` 将数据服务版本限给当前 workspace 提供者，拒绝回执可为布尔假。`registry.py:1371–1402,1511–1529` 的代理可返回可调用对象。 | 普通作者优先走 workspace，显式处理拒绝，避免 `result or ()` 将拒绝误读为空。对照 `tests/kernel/test_authority_rules.py:482–510`。能力目录应带调用角色和失败语义。 |
| P3 自定义服务版本声明 | `bandscope/kernel/manifest.py:131–158,410–420`、`lifecycle.py:642–681`、`plugin_manager.py:390–413,456–477` 中，单用 `consumes_services` 的必需 ID 检查和 `extensions.dependencies` 对已知提供者的必需服务版本检查不同。核心服务另有规则。 | 用非核心提供者 1.0.0、需求 ≥2.0.0，分别只写一种声明，对照安装、启动、停用预览。先统一现有判断，避免再添第三种声明。 |
| R3 升级页面后另存 | `bandscope/builtin/persistence/service.py:410–436,468–479,544–592,1073–1082,1510–1528,2344–2349` 对普通配方先预检。已有信封另存时保留旧头，再调用当前序列化器换 payload。若新版只写新布局，可能出现新载荷配旧版本。单页 `restore_page_state`（506–530）未走同一预检。 | 缺插件占位原样往返与新版迁移应分验。用 v1→v2 改字段名、只接受一次迁移的提供者，另存再开，核对版本和载荷。对照 `tests/builtin/test_persistence.py:702–755,944–1080`。不应全局改写未知占位内容。 |

## 3　AI 用户的执行与恢复

下列为**静态**调用链。未跑外部 MCP 或模型，不推断模型优劣，也不假设内外入口共享全部行为。

1. **U1，成功文件能否在恢复时被核实。** `bandscope/contracts/persistence.py:111–120` 和 `bandscope/builtin/agent/runtime.py:96–110,2377–2385` 给出 path，`bandscope/builtin/agent/controller.py:2239–2256,2981–2989,3028–3045` 用 filename 收集摘要与待查文件。常规成功回执有漏检风险，历史中有请求名也不能保证进入该分支。组合 `tests/builtin/test_agent_plugin.py:681–690` 和 `tests/builtin/test_agent_parity2.py:373–395`，导出后分别不动、删除、同名换内容再继续。应在已授权目录内绑定实际写出文件，以读回数值独立判定科学正确性。
2. **U2，激活、迁移和撤销的责任重复。** `bandscope/builtin/agent/projects.py:775–801` 已有自测与内容绑定，见 `tests/builtin/test_agent_authoring_e2e.py:114–153`。但同 ID 替换时 `bandscope/kernel/trial.py:208–237` 在重载前捕获，成功后再应用。内核 `bandscope/kernel/lifecycle.py:2165–2197,2253–2265,2324–2349` 已排空、捕获和恢复。若旧状态在排空期间变化，外层可能覆盖较新值。安装版首次切试用还在激活后才改试用标志。对照无旧实例；记录激活时标志、状态序号、恢复次数、设置写入后失败的现场。
3. **U2，三版反例。** A、B 连续试用成功，C 通过门槛后激活失败。`lifecycle.py:2266–2322` 可回建 B，`trial.py:212–225,252–269,307–331,363–373` 失败时未将 B 置为上一份。此时 `bandscope/builtin/agent/projects.py:875–899` 再调 `restore_previous`，若成功可能回到 A。对照 `tests/kernel/test_projects_trial.py:189–201` 的主动撤销及 `tests/builtin/test_agent_authoring_e2e.py:256–309` 的单版失败。自动保护与主动撤销需分开，逐次核对实际运行标记、内容摘要和剩余回滚副本。
4. **U3，取消回执与磁盘可能不同。** 以下路径均在 `bandscope/builtin/agent/`。`controller.py:82–95,1948–1977,2051–2064,3427–3458,3546–3553` 后台导出、一次性计算的提交路径与同步写入记录不同，后台通用分支仅搜索传取消令牌。`jobs.py:321–354,429–445,473–487` 丢迟到结果，控制器可报 executed=False。对照 `tests/builtin/test_agent_parity2.py:547–600` 的测量取消，分别暂停在排队、写前、写后回执前，核对磁盘与历史。完成情况未知时应先查证再重试。
5. **U3，多输出部分成功。** `tools.py:715–723` 允许多输出，`one_shot.py:758–780` 逐个检查和写入，第二个已存在时首个可能已落盘，失败回执丢失已写清单。`operation_history.py:30–33,195–210` 还可能按 file_exists 判为未执行。扩展 `tests/builtin/test_agent_plugin.py:749–763` 的单输出对照，预置第二文件并交换顺序，验证旧文件不变、首项可追溯、仅补做未成功项。先明确整批原子性或逐项回执，再设计恢复行为。

## 4　维护成本与交叉轮入口

- 架构守护已有契约冻结、依赖方向和页面分派检测（`tests/architecture/test_pluginization_invariants.py:835–1087,1103–1265`）。这些检查不能证明不同提供者的坐标语义、代理授权、排空与回滚一致。建议优先把上面的小反例放进既有责任测试，跨层只补必要联测。
- `docs/architecture/repository-map.md:51,66` 仍列 2.0.5，`docs/development/plugins.md:82` 写 2.1.0，当前 `bandscope/app_metadata.py:11`、`bandscope/kernel/compat.py:24–29`、`bandscope/builtin/product_manifest.json:5` 为 2.2.2，`bandscope/contracts/__init__.py:18` 的契约版本另为 2.0-rc1。用源码核对最低可用版本和角色，勿按旧文档数字限制作者。
- **待交叉复核。** 1D 要求区分自绘、官方控件写入、第三方主动调用和跨重建恢复。陌生任务宜沿用 R2 并列峰、P2 换提供者及 U3 部分成功作负对照。收到指定结论后逐条记录原话所指范围、反例、修正及未决分歧。首轮未运行完整自动化套件、桌面视觉验收、安装包、真实数据或模型联调。

## 5　I3 指定交叉复核

以上保留首轮原判。此节读了 [总指挥抽查 1–4](checks.md)、[A](A.md)、[B](B.md)、[D](D.md)、[E](E.md) 的相关段落与 [C 题](C-task.md)、[D 题](D-task.md)。**本组实测**沿用 §1 的隔离方式。引用别组实测时只复核给定链路，未将其计为本组复跑。以下简写 `B/` 为 `bandscope/builtin/`，`K/` 为 `bandscope/kernel/`。

### 5.1　改变优先级的争议

| 原判断或争议 | 复核及修正 | 优先动作和验收 |
|---|---|---|
| “按页 ID 读数据，指定范围更可靠” | **不成立。** checks §1 和 A P1 的对象错位与 §1 第 3 项的轴序不同。`B/export/service.py:299–320,781–795` 显式 displayed_current/page_raw 先抓数据，成功返回错误对象也不会走异常回退；两条路径还都允许源变换与页去噪。`B/data/service.py:1781–1817` 无源时可取活动源。只转置治不了曲线变体数据。相反，`B/agent/tools.py:565–578`、`runtime.py:2377–2385` 的常规导出没传 scope，不能把此错直接归到每次 AI 导出。 | **优先于扩充格式。** 先验对象与来源，再验维名、轴、变换和掩膜。已知无源结果不能在未请求源时借用活动源。对照有源 EDC、无源曲线、路径切片及合法全源导出，重开文件逐项核对。 |
| “修复一次选择掩膜即可解决全部测量偏差” | **不成立。** checks §2 的分组重建（`B/agent/operations.py:1039–1046`）、逐帧只按首帧裁剪边界切数组（1719–1736）、按层号包围区间判图像对齐（830–837）分别会丢有效点条件、内部空洞、离散层集合。§1 第 2 项未分组、未裁剪也独立复现了换轴错位。 | **优先于新增峰判据或模型规则。** 单测四处，再组合“错轴掩膜＋分组”和“裁空＋逐帧缺测”。同时检查数值、有效计数、选中层集合和图像对齐。连续范围的正例不能代替离散层反例。 |
| “A 的目录可用性问题只需补参数说明” | **低估写错对象的风险。** A P2/P3 已给实测。`B/shell/service.py:620–649` 只据注册及 when 标可用。`B/slicing/entry.py:481–485` 查不到显式父页时传 None，`runtime.py:925–930` 再取活动页。`B/local_enhancement/service.py:95–104` 全锁没传目标却按请求页发事件。`B/crop_selection/entry.py:301–318` 命令直连管理器，`service.py:75–90,266–284` 服务另验修订。 | **先排除误写，再改目录。** 省略 ID 与显式失效分测，命令与服务交叉写后比对目标、非目标、事件和修订。A 的 52 项仅对应当时 13 插件。P4 的加载差异另看 `B/data/entry.py:309–325` 与 `service.py:623–688`，加载命令和按键批读不能互换。 |
| “1D 需要新建宿主工具才能联动” | **否。** checks §4 验了接线，B:57–74 的真实槽位、注入滚轮、标准页、外部瀑布图与代理拒绝，把 §2 的双端单测提升为离屏链路证据。自绘接线依赖未列入控制器契约的钩子；使用标准 1d 画布不需要自写四方法。只有快照即可亮按钮，复位后设定比与实际倍率可以不同。 | **先补兼容性和目标检查。** `B/canvas/curve_zoom_toolbar.py:575–591` 取画布焦点写入。B 的焦点分裂由直接调用画布切焦触发，正常工作区切焦不应混判。加切焦、延迟首帧、读而不可写、跨页复位用例，核对实际轴限。未证明发行包、真实鼠标或独立缩放状态能跨重建恢复。 |
| “第三次试用失败可能多退一版” | **上调为已复现的跨层错误。** D:20–32 以真实 TrialManager 和模拟确认复现 0.3 失败、回执 0.2、实际 0.1，与 §3 第 3 项一致。并未验证 §3 第 2 项的排空期间双重状态恢复。 | **优先于新增试用向导。** 唯一执行失败恢复的层须报告最终实例和摘要。留住主动撤销；首版失败、第三版失败、安装版转试用、确认前被拒分开测。 |

### 5.2　E 的帧路径与 C 题

**本组实测，支持 E:88、94 的可行性，但收窄“原始”含义。** 用真实 DataService、HomePageProvider、AgentRuntime 的页面取快照方法和测量函数，替身提供固定目标、三个无视图页及服务目录。2×2×4×3 中每个空间点的三帧谱为 [1,2,3,4]、[4,3,2,1]、[2,2,2,2]。分别传 frame_index 0、1、2，回读帧号正确，峰索引为 3、0、0。路径见 `B/agent/runtime.py:1245–1323,2232–2258`、`B/display_controls/home_page.py:701–714`、`B/data/service.py:1719–1731,2005–2054,2192–2201`。这里验证的是无视图页，已挂载但未聚焦时画布快照有更高优先级。未直接测试建页授权或真实焦点。

**新反例。** 注册匹配的合成源变换，只将强度沿 E 逆序，帧 0 的峰索引变成 0。直接以 `scope="source_raw"` 抓取仍报 source_raw，返回 [4,3,2,1] 和变换 ID test；显式 `include_source_transforms=False` 才得 [1,2,3,4]。`B/agent/operations.py:1641–1655` 的 scan 没传此开关，见 `B/data/service.py:1821–1849,1857–1908,2176–2181`。因此 profile 与 scan 总量相符也无法独立证明未处理，逐能格 scan 同样受此限制。C 固定初态无额外处理，反例不否定其数值结果。应先让测量回执能证明源变换链和实际帧，再比较调用数。E 的 26 次是指定路径估计。

**本组实测，数值与输出模型分层通过。** 根据 C 题合成规则构建 float64 四维数组，逐帧提供已选定的三维快照，固定目标，独立运行 14 次 `prepare_numeric_view → compute_numeric_measurement`，使用物理 X、Y、E 范围。每格各区 6 点，求和与平均峰位相同。仅此无噪声题用 trace 极差为零判无峰。150 fs 的 A 区仍返回 −40 meV 边界峰，但最小最大均为 18，必须剔除。得到 A 为 [−106,−92,−92,−66,缺,−84,−104]，B 为 [−154,−144,−150,−140,−156,−146,−148] meV。基准 50 meV，变化 [−2,2,8,24,缺,12,−6] meV，最大为 70 fs 的 +24 meV。与 C 判据一致。**此处直接提供帧和已知时间轴**，与上段独立小样本不能拼成整条工具已通过的结论。

**输出反例与复用。** 单曲线 `base_curve` 提交自定义纵轴和中间 null，实测渲染模型保留 NaN，却写成 Intensity (a.u.)（`B/spectral_analysis/contexts.py:938–951`）。改用 `builtin:generic_curves` 单条 series，实测 `create_initial_params → compute_context` 保留七个非等距延迟、fs 和 meV 标签、第五点 NaN。见 `B/agent/tools.py:42–69,556–564`、`B/spectral_analysis/common.py:411–454,632–653`、`providers.py:653–676,1232–1252`。无需为此新造差值页。尚缺经工具建页、图上断线与单位、重开后取证、原页未变化及权限的整体验收。

### 5.3　D 题与作者环境

- **算法可行，输入须可辨认。** 依题面手算图 A 列最大值为 [2,5,4,1,6,3,5,2]。用严格小于阈值判弱，按原序断段，默认、阈值 6、变更后允许单列分别为 1、2、4 段。图 B 是有效输入零段，空工作区应报无输入。无需注册新页型。对 D:75–77 的画布路径，补验取到的是本次切图后的快照；无图或挂载未完成先清旧结果。题面不要求掩膜和 NaN，不拿额外负例扣分。
- **交互自测不等于 A→B→空白。** `bandscope/contracts/agent.py:216–225`、`K/selftest_runner.py:510–558` 的内建 2d 样本是 8×10、强度 0 到 0.79。阈值 5 和 6 时全弱，无法检出阈值根本没更新。应以题面数组做业务数值断言，再用跨样本范围的阈值验证控件确实传参，另留真实页面切换证据。附带静态发现，同函数 3d 与 4d_scan 的头两维为 5×4，复用的轴长却为 10、8；这不影响 D 的 2D 判分，不能拿这些体样本直接验物理轴。
- **区分 D 的三类阻点。** D:13–18 的默认目录分离可由 `K/plugin_manager.py:198–199`、`B/agent/runtime.py:285–291`、`projects.py:157–158` 核对，影响从界面导入再移交，纯助手新建工程不必经过它。D:34–42 的包内缺入口与 `K/packaging.py:139–141`、`K/selftest_runner.py:919–934` 相符，影响解包重测。D 题只交可编辑工程，不能把分发缺陷当作本题必然失败。变更后须重验当前内容、数值、开关与空白态。未制作、运行或安装 D 题插件。
