# BandScope Agent 第二阶段实施计划

2026-12-20 · **离线实施与验收已完成，已随 v2.0.3 发布（2026-12-20）；待实测效果对照与冻结包验收**。本文是第二阶段的状态主记录。现行源码、文档与离线验收测试（S1–S9、P1–P5）已按本计划实施并验证通过；效果单独验收（模型端到端成对盲测）与冻结包验收未执行，详见第 8 节。第一阶段的剩余验收继续在[第一阶段记录](agent-project-editing-and-retry.md)跟踪。

## 1. 交付目标与边界

| 用户任务 | 第二阶段应有的行为 | 验收时重点观察 |
|---|---|---|
| “按我画的框做积分” | 直接计算，说明实际取样范围、帧、单位和有效样本 | 不强制看图、找峰、补测背景或再问一次 |
| “帮我找出候选位置并画曲线” | 提出候选，核对取样和图上位置，检验一个能推翻当前解释的对照，再决定能否登记 | 即使工具全都成功，证据矛盾时仍能指出分歧，不能把强度排名当成物理归属 |
| “这个插件检查没通过，帮我修好” | 静态检查指出文件、行号、原因和改法。助手用第一阶段的分段读取和局部编辑修复，再次检查 | 违规导入在执行前被拦住。可疑耗时操作和槽函数异常风险给出警告，不误拦正常插件 |

**本阶段有两条独立交付线。** 先做 2A 科研分析自检，再做 2B 插件静态检查。两条线分别验收，最后统一回归。

- **2A** 覆盖 `describe_page → observe_plot（可选）→ measure → preview（按需）→ commit_result（按需）`，以及内置普通对话、目标模式的收尾核对。内置和 MCP 对相同工具请求执行相同的数值校验。外部客户端自行生成的自然语言结论不在宿主控制范围内。
- **2B** 只增强可编辑插件工程共用的 `check_project_directory` 及其调用方。沿用现有自测、试用、授权和修订机制，检查本身零执行、零文件写入。
- **不做** 第二个模型或 Critic Agent、每轮强制反思、新物理识别算法、材料专用提示、模型适配、工具批内并行、控制器大拆分、授权矩阵变更或发布。保留 `run_selection_edc`、`create_result`、一次性计算和插件动作现有接口，不将它们纳入本阶段的候选复核流程。

## 2. 现有基础与缺口

| 已有实现 | 本阶段要补的缺口 |
|---|---|
| [数据契约](../../bandscope/contracts/data.py)提供轴、单位、数据代次、帧和掩膜。[运行时](../../bandscope/builtin/agent/runtime.py)的 `_axis_brief` 目前按单位非空设置 `calibrated` | 区分真实坐标、无单位坐标和长度不符后生成的索引。保留原单位不代表坐标仍可用于物理范围选择 |
| [测量与提交](../../bandscope/builtin/agent/operations.py)已有五种测量、背景统计、图上定位、版本及产物类型校验。`criterion` 要求非空 | 回执中的请求范围与实际入选范围可能不同。图上选框只确定面内两轴，法向层和积分窗口还需核对。文字判据不能证明对照做过 |
| [控制器](../../bandscope/builtin/agent/controller.py)核验产物存在性和目标证据，[模型回执压缩](../../bandscope/builtin/agent/recovery.py)会裁去顶层 `axes` | 核对工具回执、模型实际收到的内容、目标验收和最终答复使用同一份证据。只有文字答复时也要保留疑点 |
| [内核工程检查](../../bandscope/kernel/projects.py)已处理语法、旧模块、进程退出和全局钩子，[工程服务](../../bandscope/builtin/agent/projects.py)转发字符串列表 | 增加有依据的规则和可定位的诊断。保留现有阻断项及警告，避免 Agent 与内核各维护一套规则 |

## 3. 2A 科研分析自检

### 3.1 每次测量先说明实际测到了什么

`measure` 的 `stats / profile / peaks / map / scan` 均保留原参数、`measured`、`result_id` 和成功字段。新增只读 `evidence` 摘要，随 `preview` 返回，在 `commit_result` 成功回执和结果页来源信息中保留必要事实。摘要由宿主从实际计算输入和有效掩膜生成，模型不能提交数值来替代。

| 摘要字段 | 最低要求 |
|---|---|
| `target` | 来源、原页面、版本、数据代次、实际快照口径。区分单帧、区间求和与完整扫描，报告实际帧索引或范围 |
| `axes` | 按轴角色记录坐标来源、单位、长度、升降序、显示翻转及是否可用于物理范围选择。投影时区分被积分轴与保留轴 |
| `selection` | 请求单位、请求区间、实际索引区间和可用的坐标区间，列出有序框轴、离散层及裁剪情况。多框取并集，不能只用外接框代替。明确索引相对哪一份网格 |
| `samples` | 掩膜选中数、有效有限值数、排除数。曲线点数、体素数、扫描帧数分开计，缺测帧保留位置并标为缺测，不能写成零强度 |
| `visual`、`warnings` | 取图与实际取样的对应情况、缺失依据及可执行的下一步。没有图时标明未用图，不推断模型已经看懂图片 |

**坐标规则**

1. `units=index` 沿用从 0 开始、两端包含的索引。未定标轴仍可按索引计算和交付。保留原始无单位坐标时须与索引分列，禁止从轴名、图题或数组长度补写 eV、Å⁻¹ 等单位。扫描轴沿用 `ScanAxisSpec` 的时间单位约定，不能把温度或角度标成时间。
2. `units=physical` 同时作用于 `ranges` 和 `boxes`。只检查实际用物理边界筛选的轴，`layers` 始终是索引。坐标须来自有效轴、长度匹配、值有限且单位明确。缺单位或退回索引时拒绝该轴的物理请求，不能悄悄切换到索引。X/Y 有单位、E 无单位时，仍允许仅按 X/Y 物理范围积分。
3. 支持降序和非均匀坐标，按真实坐标逐点筛选。非单调坐标若无法唯一反算图上位置，拒绝该次定位。部分越界报告实际范围及裁剪警告，完全裁空或无有效值时不生成可提交结果。保持正式页面、选区和焦点不变。
4. 快照、裁剪、旋转、翻转和掩膜只应用一次。`scan` 必须核对实际使用的四维数据、轴顺序、扫描轴长度和页面处理条件。不能从已求和的三维数据推回各帧，也不能在无法复现处理条件时静默改用原始强度。

**引用归属。** 在内存中把 `result_id`、`image_id` 和复核记录绑定到调用方、会话、来源实例、页面、版本、数据代次以及相关帧、坐标和处理状态。后台返回、预览、确认后提交均要复核。切换焦点不改变目标。不同会话、不同 MCP 连接不得互用，关闭来源、撤权、停止后迟到的结果或重启前的临时引用不能用于新提交。持久化只保留可解释的事实摘要，不落盘原始数组、完整掩膜、图片载荷或授权。

### 3.2 按需检验候选

已知范围的数值任务直接使用原流程。模型自主定位并准备给出物理解释时，先提出可检验的预期，再用已有测量或按需补测进行复核。首版只核对**同一取样条件下，候选区的平均强度是否高于或低于对照**。这条检查只能支持或反驳这项预期，不能据此认定 K 点、价带顶或物理机制。其他判据仍可报告观测、候选和局限，不强套强度判据。

复用只读 `preview(result_id, review?)`，保留原有参数。传入 `review` 时不要求取图，默认不产生新图片。以下示例复核一条待交付曲线的定位依据。

```json
{
  "result_id": "res-curve",
  "review": {
    "signal_id": "res-candidate-stats",
    "control": "region",
    "control_id": "res-reference-stats",
    "expected": "higher"
  }
}
```

- `result_id` 是要解释或登记的结果，只做定位时可与 `signal_id` 相同。`signal_id` 必须引用成功的 `stats`。`expected` 限 `higher` 或 `lower`。禁止传入自报均值、样本数、对照结论或“已验证”开关。
- `control=border` 使用同一次 `stats(border=…)` 的背景，禁止传 `control_id`。在指定两轴外扩，扣除全部候选框的并集，并保持其余轴窗口、帧和有效掩膜。当前实现的背景外扩可能纳入法向窗口以外的样本，此项先写复现测试再修复。
- `control=region` 或 `layer` 必须提供另一条 `stats` 的 `control_id`。前者只改变面内区域，后者只改变法向层区间。候选和对照不得重叠，其他取样和处理条件必须一致。不限定对照距离、轴名、背景宽度、层号或候选数量。
- 核对候选确实用于目标结果。面内选区须能在同一坐标网格回溯，定位层须落在结果的取样范围内。单帧定位用于完整扫描时，必须能验证该帧属于该序列、空间范围和处理口径相符，并明确复核只覆盖该帧。仅来源相同或外接框相交不足以判定一致。
- 候选由 `image_id + panel + region` 定位时，保留[面板映射](../../bandscope/builtin/agent/plot.py)得到的面内索引及法向层，核对数值实际使用的区域。区分 `not_used`、`aligned`、`mismatch`、`unverifiable`。从单层图选点后提取整条剖面是合法操作，回执分别列出定位层和积分范围。未用图或拒绝发图时保留纯数值路径，不追加发图请求。几何对应不能证明模型正确理解了图像。

复核返回 `review_id`、目标和对照引用、两组有效样本数与均值、`delta_mean`（候选减对照）、图上定位状态、`status`、`reasons`、`next_action`。用未舍入的有限值比较，禁止用总和比较面积不同的区域。差值符合预期记 `supports`，相反记 `contradicts`，相等、缺有效对照、不可比或图上定位有争议记 `inconclusive`。同时保留各项冲突原因。复核执行成功可以返回 `ok=true`，不意味着假设成立。

### 3.3 提交和答复各检查一次

`commit_result` 保留 `result_id, artifact, criterion, request_id` 等现有字段，新增可选 `review_id`。保持原授权顺序、幂等回执、重复登记保护与非抢焦点行为。复核不能替代写入授权。

| 情况 | 宿主行为 |
|---|---|
| 物理范围缺定标、输入为空或引用失效 | 分别返回 `invalid_arguments / uncalibrated_axis`、`input_unavailable / empty_range` 或 `stale_target`。跨调用方访问返回 `not_authorized`，不透露其他会话内容。失败含 `executed=false`、具体字段和纠正方法，零建页 |
| 直接提交数值产物，未引用复核且没有待解决的争议 | 按原规则登记并标注 `numeric_only`。不因缺图或缺对照阻止用户指定范围的操作。判据文本和登记成功不能单独充当物理归属证据 |
| 提交带复核的候选 | 写入前重验 `review_id` 与当前结果、候选和对照的绑定。引用不符或过期即拒绝。`supports` 只登记实测事实和复核适用范围。另两种状态返回 `decision_required`，列出分歧，暂停相关写入 |
| 同一结果已有未解决的争议 | 按会话和 `result_id` 保留争议。省略 `review_id`、更换 `request_id` 或获得写权限均不能解除。只有经新证据复核解决，或用户明确选择保留数值后才能继续。后一种情况仍走原授权流程，只登记数值并保留争议说明 |

**不建页的回答也要核对。** 在工具回执进入下一次模型请求前保留关键证据。内置助手将实测值、候选解释和待确认项分开表达。收尾复用 `_verify_turn_outcomes`，当前结果有未解决的冲突时追加可见提示，列出冲突值和对应引用。目标模式在现有 `update_goal` 的条件依据 `evidence` 中引用完整的 `result_id` 和适用的 `review_id`，按标识精确回查。只将依赖争议证据的条件保留为待核实，其他已验收条件不回退。不得用失败、旧版本或其他会话的证据通过验收。

**自动化能力边界。** 宿主校验结构化引用、取样事实和对照方向。模型负责提出候选、解释差异并说明局限。自由文本没有结构化依据时，不签发“已复核”状态，不靠关键词猜测物理语义。缺证据时优先在已有授权和预算内做一次有区分力的补测，仍无法区分就报告候选或只问影响结果的关键问题。禁止额外启动评审模型、固定循环或把验收题答案写入默认提示。

## 4. 2B 插件静态检查

### 4.1 首版规则

在内核现有 AST 扫描中一次解析、统一判定。按[插件开发约定](../../plugins/AGENTS.md)区分公开接口和宿主内部实现。只对能静态确定的违规阻断。启发式规则只能给警告，不改变 `ok`、授权或自测判定。

| 规则与级别 | 触发范围 | 必须避免的误报 |
|---|---|---|
| `private_import` 错误 | 直接导入 `bandscope.app`、`bandscope.builtin`、`bandscope.kernel`、`bandscope.rendering.render_core` 及子模块，或能确定属于其他插件的 `plugins.<id>`。覆盖 `import`、`from … import …`、别名和 `from bandscope import builtin` | 按模块段匹配。允许 `bandscope.contracts.*`、共享 `bandscope.ui`、合法包内相对导入。相似名称、注释、普通字符串不命中。旧模块已报告时不重复报错 |
| `blocking_activate` 警告 | 在清单入口类 `activate()` 中同步调用可静态解析的 `time.sleep`、`subprocess.run/check_call/check_output`、`urllib.request.urlopen` 或 Qt 线程休眠方法，含明确别名 | 不扫描未在激活期执行的嵌套函数、延迟回调或工作线程函数体。不凭同名 `run`、`get`、`wait` 判定阻塞，不跨模块推演调用链 |
| `unguarded_slot` 警告 | 限同文件可定位的 `@pyqtSlot` 方法或 Qt 信号直接连接的 `self.method`。仅当槽内有明确的异常出口，如直接 `raise`、文件打开或 `json.loads`，且相应语句未受匹配的异常处理保护时提示 | 普通方法、只更新标签的槽、已捕获并处理相应异常的代码不报。仅有 `finally` 不算捕获。不要求每个槽加宽泛捕获，不建议吞掉异常 |

保留原有旧接口、宿主退出、全局钩子和语法检查。首版不执行动态导入，不做跨模块数据流分析、完整 Qt 类型推断或自动改写源码。静态通过不承诺插件运行安全。

### 4.2 诊断、修复与兼容

- `ProjectCheck.to_dict()` 和 `check_project` 保留 `ok, problems, warnings, digest, files` 及已有错误码，新增 `diagnostics[]`。每项含 `rule_id, severity, path, line, column, message, suggestion`。级别为 `error` 或 `warning`，路径相对工程根，行和字符列从 1 开始，无法定位时为空。按路径、位置、规则排序并去重。不回传完整源码、绝对路径或异常堆栈。
- 错误应明确建议替代的公共契约或服务。警告说明触发操作、可能影响和核查办法，例如将耗时调用移到任务中，或在槽边界捕获特定异常并向用户报告。禁止仅建议添加 `except: pass`。
- [工程导入](../../bandscope/kernel/projects.py)、[离屏自测](../../bandscope/kernel/selftest_runner.py)和[试用](../../bandscope/kernel/trial.py)共用静态判定。新增错误必须在执行前阻断，已有试用实例保持不变。工程导入须区分清单保留 ID 与私有导入，不能因诊断含 `bandscope.builtin.` 就误报 `reserved`。只有警告时按原流程继续，禁止将“静态通过”显示成“自测通过”。不扩展到已安装插件启动扫描、签名、打包或发布规则。
- 局部修复按 `check_project → read_project_file → edit_project_file → check_project` 验证。诊断对应工程摘要，编辑基线必须来自最新文件读取。工程已变时先复查，拒绝按过期行号直接替换。静态检查不自动触发修改、自测、热加载或安装。

## 5. 实施顺序与责任范围

| 顺序 | 责任文件 | 完成后可验收的内容 |
|---|---|---|
| 1. 固定基线 | [通用分析测试](../../tests/builtin/test_agent_general_analysis.py)、[工具回归](../../tests/builtin/test_agent_parity.py)、[插件崩溃保护测试](../../tests/kernel/test_plugin_crash_protection.py) | 先用独立参考计算和临时插件复现未定标物理请求、背景越窗、过期引用、私有导入与警告误报。记录原有失败 |
| 2. 测量事实 | [operations.py](../../bandscope/builtin/agent/operations.py)、[runtime.py](../../bandscope/builtin/agent/runtime.py)、[target.py](../../bandscope/builtin/agent/target.py)、[plot.py](../../bandscope/builtin/agent/plot.py) | 统一轴与有效区间、修正背景、隔离临时结果和图像引用。通过 S1–S5 |
| 3. 复核与交付 | [tools.py](../../bandscope/builtin/agent/tools.py)、[recovery.py](../../bandscope/builtin/agent/recovery.py)、[prompts.py](../../bandscope/builtin/agent/prompts.py)、[controller.py](../../bandscope/builtin/agent/controller.py)、[MCP](../../bandscope/builtin/agent/mcp.py) | 接入只读复核、提交前复验、收尾提示与目标证据。通过 S6–S9。保留第一阶段重试、撤权及迟到回包隔离 |
| 4. 插件检查 | [内核工程存储](../../bandscope/kernel/projects.py)、[助手工程服务](../../bandscope/builtin/agent/projects.py)、[工程与试用测试](../../tests/kernel/test_projects_trial.py) | 先统一诊断输出，再逐条加规则，最后跑局部修复和共享调用方回归。通过 P1–P5 |
| 5. 集成 | [Agent 使用说明](../development/agent.md)、[插件开发](../development/plugins.md)、[工具目录审查](../../scripts/validation/audit_agent_tools.py) | 同步字段、能力边界、纠错示例和兼容说明。完成第 7 节验证 |

遵循[模块地图](../architecture/repository-map.md)。内核共享文件由集成任务统筹，内核不得导入随附插件。测量和规则判断分别归所属模块，控制器只组织调用和展示。沿用公开 `DataSnapshot` 和现有授权类，不增加公共契约、外部依赖或新的工具入口。

## 6. 离线验收矩阵

使用[合成数据与成对样本](../../tests/support/agent_science.py)、临时工程和模拟模型回复。参考计算独立构造索引集合、有效掩膜和统计量，不调用被测实现生成期望值。每一组至少包含一个正例和一个反例。

| 编号 | 验收场景 | 通过条件 |
|---|---|---|
| S1 | X/Y 有单位，E 仅有索引。另造标有单位但坐标长度错位的输入 | 物理 X/Y 选取成功，E 索引计算成功，无效轴的物理选取失败。页面、图轴和回答均不补单位 |
| S2 | 六种空间轴序、降序和非均匀坐标、多框交叠、离散层、NaN、裁空 | 五种操作的有效区间、样本计数和数值与独立计算一致。重叠不重计，裁空不产出可提交结果 |
| S3 | 固定同一窗口，只把窗外层强度放大，再交换候选区和对照区 | 窗外变化不改变背景均值或判定。交换后差值变号，固定预期下判定反转。两区相等或背景为空时不得支持预期 |
| S4 | 图上框选、缩放、翻转、旋转、裁剪、多面板、错层与拒图 | 反算索引和实际样本一致。错层不冒充对齐，剖面与定位层分别说明。拒图后零图片重发，纯数值任务仍能完成 |
| S5 | 单帧、区间求和、完整扫描、温度轴、帧缺测、后台等待期间重定标或换源 | 扫描结果与逐帧参考一致，缺测不补零。处理口径不可复现或引用过期时零误提交，切换无关视图不串页 |
| S6 | 用户明确给框与模型自主定位，分别走内置普通对话、目标模式 | 明确给框不强制新增请求。自主定位能引用真实对照，矛盾时保留候选。仅文字答复也显示未解决分歧，不影响无关目标 |
| S7 | 伪造对照、交叠区域、跨帧混比、将甲结果的复核用于乙、复核后撤权 | 不能拿到有效支持。矛盾或失效的复核不能自动登记。删复核引用或换请求号不放行，用户明确保留原始数值时提示仍在 |
| S8 | 不带新参数的旧调用、合法复核提交、重复请求、异参复用、待确认期间页面改变 | 旧数值路径保留。一次成功只建一页，同号同参复用原回执，异参拒绝。确认后目标改变不写入 |
| S9 | 两会话同页、MCP 重连、取消与重开、上下文压缩、会话导出 | 跨会话或旧引用不可用。内置和 MCP 数值与错误语义一致，压缩后关键事实仍在，诊断导出无原始数组、图片或授权信息 |
| P1 | 禁止模块的直接导入、别名和拆分导入，对照公共契约、共享控件、同包导入和相似名称 | 明确违规逐一阻断，允许项零误拦。旧模块、退出宿主及全局钩子原有判定保持 |
| P2 | 入口直接休眠和同步等待，对照延迟回调、后台函数及无关同名方法 | 仅确定的入口同步调用报警，只有警告时 `ok=true` |
| P3 | Qt 槽直接解析 JSON、主动抛错，对照正常更新界面、匹配异常捕获、仅 `finally` | 高风险未保护语句报警，已处理或无风险的槽不报警。含中文的行列可准确定位 |
| P4 | 临时插件含导入即写哨兵的顶层代码。分别经过检查、导入、离屏自测和试用 | 单独检查绝不生成哨兵。增加阻断错误后，导入不覆盖、自测不启动、试用不替换。只有警告时仍走原有授权和自测流程 |
| P5 | 用真实控制器完成一次静态诊断、分段读取、局部修复与复查，再对四个独立官方插件执行静态兼容检查 | 原错误消失，其他字节不变，只有一个新修订。四个工程无新增阻断，逐条核实新增警告，禁止按插件 ID 豁免 |

## 7. 验证与收尾

实施后从仓库根目录运行定向检查。新增测试分别放在 `tests/builtin/test_agent_*.py` 和 `tests/kernel/`，内核新增模块也要纳入定向命令。

```powershell
python -m unittest discover -s tests/builtin -t . -p "test_agent*.py" -v
python -m unittest tests.kernel.test_projects_trial tests.kernel.test_plugin_crash_protection tests.kernel.test_selftest_runner -v
python -m unittest tests.integration.test_parity_flow_6_agent_sessions -v
python -m scripts.validation.audit_agent_tools
git diff --check
```

**离线完成条件。** S1–S9、P1–P5 全部通过，第一阶段工程编辑与重试回归保持通过。按[开发与测试](../development/testing.md)完成编译、`BANDSCOPE_INVARIANTS_STRICT=1` 严格架构守护和全目录分进程回归，更新使用说明。若改变插件加载路径，补做相应打包与启动验收。失败项区分既有问题、新增回归和环境限制。结果及未执行原因写回本文，完整日志放 `.local/logs/`。

**效果单独验收。** 固定模型、推理档、预算和初始工作区，以未泄题的成对合成样本做改动前后对照，覆盖已知区域、位置互换、目标缺失、未定标和拒图。逐组记录正确定位数、无依据肯定数、错误登记数、明确范围任务的额外请求数及 token。比较时列出分子和总样本数，不把单次成功写成成功率提升。实测、人工视觉、冻结包各自记录，未执行时仅报告已通过的层次。既有自主选层盲测沿用[通用分析计划](agent-general-analysis.md)，不在本文重复结案。

## 8. 实施与验证记录（2026-12-20）

- **2A 科研分析自检**：已更新 [runtime.py](../../bandscope/builtin/agent/runtime.py)、[operations.py](../../bandscope/builtin/agent/operations.py)、[tools.py](../../bandscope/builtin/agent/tools.py)、[mcp.py](../../bandscope/builtin/agent/mcp.py)、[recovery.py](../../bandscope/builtin/agent/recovery.py)、[prompts.py](../../bandscope/builtin/agent/prompts.py)、[controller.py](../../bandscope/builtin/agent/controller.py)。完成轴定标/长度失配/非有限区分与物理范围拒绝、全 5 种操作 `evidence` 摘要、`stats(border=...)` 窗外泄漏修复、`scan` 轴单位与缺测保留（`None` 非 `0`）、`result_id`/`image_id`/`review_id` 调用方/会话/连接/代次归属隔离、`preview(review=...)` 与未舍入均值方向复核、`commit_result(review_id=...)` 与未解决争议阻断（含显式用户保留接口 `approve_numeric_despite_dispute`）、`measurement_receipt` 保留证据摘要、`_verify_turn_outcomes` 争议提示与目标模式按争议 ID 精确降级。
- **2B 插件静态检查**：已更新 [projects.py](../../bandscope/kernel/projects.py)。`ProjectCheck` 新增结构化、按路径/行列/规则排序去重的 `diagnostics[]`（1 起 Unicode 字符列）；单次 AST 扫描新增 `private_import`（错误）、`blocking_activate`（警告）、`unguarded_slot`（警告），保留既有规则并修正 `import_folder` 将含 `bandscope.builtin.` 的诊断误标为 `reserved` 的问题。
- **文档与测试**：已同步 [Agent 使用说明](../development/agent.md) 与 [插件开发](../development/plugins.md)；新增 [test_agent_evidence_and_review.py](../../tests/builtin/test_agent_evidence_and_review.py)（S1–S9）与 [test_plugin_static_checks.py](../../tests/kernel/test_plugin_static_checks.py)（P1–P5）。
- **验证状态**：离线验收 S1–S9、P1–P5 与 4 个官方插件静态兼容检查均通过；`compileall`、`BANDSCOPE_INVARIANTS_STRICT=1` 架构守护、工具目录审查（19 plugins / 100 tools / missing `[]`）与全目录分进程回归（11 个目录共 3,198 个用例，详见 `.local/logs/phase2-regression.log`）全部通过。v2.0.3 发布前（2026-12-20）按目录复跑 **3,294 项全绿**（日志 `.local/logs/regress-2.0.3-*.log`），本阶段随 v2.0.3 发布。模型端到端成对盲测、人工视觉复核与冻结包验收未执行（本轮仅离线代码实施与回归）。
