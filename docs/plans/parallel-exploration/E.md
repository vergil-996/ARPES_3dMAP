# E · 内置 Agent 如何发现能力、执行并拿到证据

基线为 `main 7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，源码 2.2.2（`bandscope/app_metadata.py:11`）。本文是[并行探索计划](../bandscope-parallel-exploration.md)的证据附件。先做独立调查，再对照 [C 题 v1](C-task.md) 和 [D 题 D-01](D-task.md)。只评内置聊天路径。文件简写以 `A/` 代表 `bandscope/builtin/agent/`，`B/` 代表 `bandscope/builtin/`，`T/` 代表 `tests/builtin/`。行号对应上述提交。

**初判**　若任务落在已知页面和测量类型内，模型可以直接填参。已有页面描述还提供了一条省掉全量插件目录的路径。陌生任务的主要风险出现在三个交接处，分别是从问题卡进入另一工作模式、从测量结果交给一次性计算、从成功回执转为可复查的产物。部分情况下工具调用成功，数据对象、坐标方向或验收证据仍不满足目标。尚无依据判断某模型会选哪条路、平均多花几步或成功率是多少。

**证据口径**　「实测」仅指本轮离线合成探测，注明直调、替身和覆盖层。「静态」含源码和既有测试断言，未重跑这些测试。「推演」指可反驳的候选路径及条件。次数按工具调用数算，同批两次调用算两次，另计模型请求、问答和授权。默认假设工具调用开启、普通模式、已有合适目标和本步授权。无权限、无图像能力、工作模式不符应分别标注。未使用外部模型、真实用户目录或实验文件，未运行陌生插件。

## 一、独立任务与工具对应

| 场景 | 最短可证片段及关键参数 | 第一处可能断开 | 能拿到的证据与限度 |
|---|---|---|---|
| 当前体页按能量求积分谱，登记曲线并导出 CSV | `describe_page` → `measure(operation=profile,axis=E)` → `commit_result(artifact=slice_dos)` → `export_1d`。复用 page_id、revision，提交携 result_id、criterion 和新 request_id，导出用 result_page_id | **难发现**，提交说明只讲 scan 对应 slice_dos，实际也接受 profile。导出目录和确认另计 | **实测**得到 numeric_only、文件落盘。**验收缺口**，文件摘要的记录与恢复依赖另一字段，见下。结果页还可单独 describe/measure |
| 查现有选区并逐框积分或加框 | 页描述取 view_id、revision 和动作 ID → 必要时单项描述 → `run_plugin_action` 执行 `builtin.crop_selection:list_selections`。积分可直接 `run_selection_edc`，登记需显式 register。多框写入可用 add_selection 的 batch_bounds，随后重新列框 | **调用条件**，包装层要求 request_id，内层在 params。批量加框还要 view_id、page_id、revision。measure.boxes 只测量 | **静态**，查回编号和范围才能说已框选。只求积分无需先改原页。见 `A/tools.py:534–543,591–598`、`A/tool_dispatch.py:153–184,325–335`、`T/test_agent_parity2.py:1410–1432` |
| 上一步临时谱再拟合，或两帧与参考帧比较 | 先看动作 ID 和单项参数。缺算法时可讨论一次性计算；可提交的曲线先登记再指定 page_id，仍须核对快照 | **能力缺口及调用偏差**，一次性输入接受 result_id 等字段，实际绑定取页面。二维按 X 裁剪还有行列问题 | **实测到解析层**，同秩可能悄悄取别的输入，异秩明确失败。不能据返回 ok 宣称已算指定谱或帧 |
| 写一款带独立动作和结果页的插件，现场调用后核对 CSV | 制作模式查契约、写工程、静态检查、双自测、按权限试用；另在分析模式查动作并运行、登记页和导出 | **模式边界**，制作的模型菜单没有 run_plugin_action、create_result、export_1d，运行中不能任意切换 | **静态**，`T/test_agent_authoring_e2e.py:103–179` 直接用运行时调用 probe.run、建页及导出，证明宿主有这条链。聊天同回合不具备这张菜单。可提前把部分验收写入隔离自测，现场验证另记 |
| 读参考工程再修改自己的大文件 | `find_project` → `search_project_files` → 按需分段 `read_project_file` → `edit_project_file` → 回读、检查及自测 | **填参条件**，只读参考不应切换写目标。局部改动要整文件 file_digest，1–8 处互不重叠且唯一匹配。整文件声明 262144 字符，模型参数 JSON 连转义总限 65536 | **静态**，冲突后重取基线。见 `A/tools.py:625–674`、`A/recovery.py:11,43–56`、`T/test_agent_project_edit_and_retry.py:334–423,492–681`。D 题另列二次修改 |

## 二、模型看到什么，发现要付出多少

### 实测的模型函数表与运行时目录

工作模式取自会话，默认 analysis（`A/sessions.py:572,708–709`）。`A/controller.py:685–704,1527–1556` 将贡献加入候选池，`A/tools.py:803–821,847–897` 再按工作模式、计划和能力白名单取名、排序。模型只接收筛后函数的说明与 schema（`A/deepseek.py:781–819`）。以下测的是组装函数，未向服务发请求。字节数均用 `len(json.dumps(value, ensure_ascii=False).encode("utf-8"))`，含 JSON 默认空格，不含系统提示、会话、传输封装及图片。

| 模式 | 有视觉，函数数 / schema 载荷字节 | 无视觉，函数数 / 字节 |
|---|---:|---:|
| 分析普通或目标 | 25 / 25921 | 24 / 23776 |
| 分析计划阶段 | 16 / 15467 | 15 / 13322 |
| 制作普通或目标 | 23 / 18425 | 23 / 18425 |
| 制作计划阶段 | 14 / 10374 | 14 / 10374 |

纯聊天且仍支持工具时只给 4 项交互工具，禁用工具调用时为 0。无视觉分析还会裁去指图与预览图片参数。计划批准后重建执行菜单，移除 present_plan（`A/controller.py:1534–1536,2711–2722`）。分析计划阶段有 list/describe_plugin_action，无 run_plugin_action、list_page_types、create_result；制作计划有契约、工程读取和检查，无写入、自测和试用。计划期仍有 task_stop，不能仅由“只读”字面推断所有调用无影响。

| 隔离内核配置 | catalog 项数 | list_plugin_actions 贡献数 / 整份回执字节 | 适用页型 / 单位约束非空数 | 带示例数 |
|---|---:|---:|---:|---:|
| 15 个随附插件 | 94 | 53 / 37474 | 0 / 0 | 51 |
| 再激活仓库四个官方插件 | 101 | 60 / 41000 | 0 / 0 | 58 |

**实测**　四个官方插件加入后，60 个贡献 ID 与上述各模式的顶层函数名交集仍为空。逐项比较，53/53 和 60/60 的列表条目与单项描述的 `tool` 内容相同。内置工具能单项查声明，列表只列贡献，包装执行也只接受贡献（`A/runtime.py:1326–1385,2393–2420`、`A/tool_dispatch.py:153–184`）。`docs/development/agent.md:48–50` 对列表范围的表述偏宽。字段为空只说明不能依靠这两个结构化字段过滤，不排除文字描述带条件，也不意味着动作适用于所有页面。

**可省下的探索**　已知 ID 和参数可直接包装执行。已要取 revision 时，`describe_page.available_actions` 同时给出全部实时贡献名（随附配置实测 53），没有按页型筛选（`A/runtime.py:2098–2134`）。看到候选名可只查单项，如 add_selection 的完整回执为 1734 字节。确实不知道名称时，list 无参数，一次已含参数和示例，可直接执行，重复 describe 不会带来新契约。由此不宜把 list → describe → run 规定成每次必经步骤。目录异常时也可能返回空集合，停用后原 ID 可能 not_found，需区分没装、取目录失败、已经停用。

**制作检索**　`inspect_plugin_contracts(topic)` 与 `query_plugin_api(section 或 query)` 共用解析器，后者 section 优先（`A/runtime.py:2422–2429`）。四个官方插件已加载时，两入口同题回执相等。空主题 8046 字节，canvas 11772，PageViewController 21767，services 15796，ext.spectral_analyses 1471，all 76449。类名命中会展开整个匹配模块，精确类名未必更短。检索“缩放倍率比例”或 set_zoom_ratio 得到 ok=true 和“未找到主题”，只证实此词没命中。见 `A/contracts_introspection.py:680–743,817–875`。建议以短索引、按符号返回签名和显式命中状态做对照，保留查模块全文的能力。

### 从用户选择到实际可调用工具

1. **静态，路径切换有落差。** `A/prompts.py:44–53,393–408` 指示用 ask_user 给出 switch_to_authoring、oneshot_code、manual_input，无效项填 disabled_reason。实际选项结构未声明最后这个字段，额外字段被拒（`A/tools.py:81–88,396–417`）。普通答卡经 `A/dialog.py:4182–4183`、`A/card_flow.py:79–138`、`A/controller.py:2605–2648,2153–2161` 记答案并接续原 Turn，未见按选项切换菜单。对照计划批准确实 reconfigure。运行中切模式受限（同文件 494–511），空闲时新消息明确“进入插件制作”另有切换入口（97–105、785–797、1453–1459）。建议脚本对比答卡前后下一请求的实际 tools、决策保留和授权，不能将卡片文字当成已完成切换。
2. **实测可见性，未执行受限代码。** 普通分析的 `ANALYSIS_TOOLS` 已含 run_oneshot_code，oneshot=False 时仍在表中，开关只会重复加入；提示中部分说明却依赖开关（`A/tools.py:715–724,803–807,868–871`、`A/prompts.py:259–260,455–457`）。工具在表中不能证明用户已选择路径、操作已获授权或隔离环境可用。应分别核对可见、已选、授权和执行结果。
3. **局部实测，第三方合法参数可能无法表达。** 构造只读贡献，仅声明必填字符串 image_id。经真实 `AgentRuntime._tool_from_contribution` 和 `resolve_catalog_entry`，`params={"image_id":"im1"}` 被要求提供 region，补 region 又报 unexpected_field。仅将字段改为 frame_id，分派计划为 execute。没有运行处理器。原因是 `A/tools.py:137–180` 依字段名触发内置校验，`A/runtime.py:1342–1371` 和 `A/tool_dispatch.py:153–184` 对贡献也走同一验证。operation 和 layers 等组合有同类风险，未逐项实测。建议仅把专用规则绑定对应工具，保留通用校验、自由参数大小限制和授权，回归真实 measure 及同名第三方字段。

**上下文风险（静态）**　仅成功的 measure/preview 会经 `measurement_receipt` 消除部分重复项，其他目录回执按 JSON 进入历史（`A/recovery.py:21–29`、`A/deepseek.py:1355–1370`）。按内部粗估字节除四，41000 字节约对应 10250 个估算单位，并非服务端 token 统计。无 usage 的估算分支已计入工具表，写回 used 后，下次 `_size` 还会叠加工具表（同文件 558–560、577–596、821–831、955–972、1268–1276）。窗口压缩可从最新用户消息之后删去前面的整组调用，只有该消息之前的 old 被送摘要（858–889）。是否发生取决于窗口、历史和服务上报。建议小窗口回放同一长目录，有无 usage 各一组，核对下一请求保留的 ID、revision、测试摘要及重查次数，不把预估偏差写成实际计费。

## 三、执行时能否信任输入与产物

### 科研输入与回读

**一次性计算的输入绑定（局部实测，优先处理）**　`A/tools.py:368–383` 接受 result_id、revision、frames、reference。结构检查保留它们，但 `A/runtime.py:2672–2740` 依据 page_id、source_id 或当前目标取快照，只裁 ranges、核秩。`A/one_shot.py:378–398,444–467,701–720` 组装数据、轴、索引和另给的 params，并未把上述选择字段变成送算条件。以下只测解析器及返回数组，没有启动沙箱或执行模型代码。

| 最小复核场景 | 实测与边界 | 验收建议 |
|---|---|---|
| 对合成主页做 profile，传其 result_id、过期 revision、frames=[2]、reference=[0]，省略页和源 | kind=curve 报 rank_mismatch，实际秩 3；kind=volume3d 却取回当前页 4×3×5。换 volume4d 仍报秩 3。目标回落见 `A/runtime.py:1232–1243,1291–1323` | 同秩不同内容的 A/B 结果、失效版本和不存在 ID 都必须核对对象及代次，不能默认改算当前页。已有 `A/operations.py:1932–1949` 的结果归属检查可复用 |
| 注入 2×2×2×3 四维快照，请求第 2 帧与参照 0 | 返回时间索引仍为 [0,1,2]，无单独参考集。完整四维快照可由代码自行选帧，但必须确实拿到这种快照且明示约定。输入连轴和索引共限 32 MiB | 回执应给出实际帧、参考帧及来源范围，核对送算数组，不支持时明确拒绝。`T/test_agent_plugin.py:706–727` 的替身解析器不能验证宿主绑定 |
| 用 `B/slicing/common.py:201–218` 构造显示数组按行 0…8 的 3×3 图，X、Y 均为 0…2，取 X=[0,0] | 标准测量 `_canonical` 转置后首列为 [0,3,6]，一次性解析器却取首行 [0,1,2]。和分别为 9 和 3。方阵维数仍合法，取中列时两者和相同会漏检 | 按 `A/operations.py:383–408` 与快照维序对齐。再用非方阵、倒轴、X/Y 单独裁剪和不等坐标复测，并区分物理范围与索引 |

**导出落盘和恢复（实测回执，静态追踪恢复）**　合成体页 E 向 profile → slice_dos，提交报告 numeric_only。auto 档未确认时两种导出均返回 confirmation_required，目录无文件。隔离回调同意后，对同一个一维页分别调用 export_1d 和 export_map，两个不同文件名均成功、各 78 字节，键为 ok、code、message、path、format。二者同走 `A/runtime.py:2353–2391`，不能把工具名当维度验证。未核验每行值。`bandscope/contracts/persistence.py:111–120` 与 `A/runtime.py:96–110` 的对象转换不保证保留字节数。`A/controller.py:2239–2256,2956–2989,3028–3045` 却依赖 result.filename 或已有文件证据记录摘要与查缺失；`T/test_agent_harness_repro.py:99–105,250–303` 的替身多给了 filename。建议用实际回执验证关闭后删除、同名换内容、移动文件的核对卡，另验 CSV 坐标次序、单位和缺测表示。只修复文件定位不能证明科学内容正确。

### 规划、出错与长任务（静态）

| 环节 | 已有保护与反例 | 最小验证 |
|---|---|---|
| 计划与完成 | 计划批准会更新执行菜单。模型可直接给文本结束；update_goal 接受模型报告，complete 后仍可等待答卡。`A/controller.py:1892–1909,1937–1945`、`A/goal_verification.py:243–249,303–328`、`T/test_agent_parity.py:487–498`、`T/test_agent_coordination.py:138–172`、`T/test_agent_parity2.py:750–773` | 单独记录回合终态、模型自评、真实页面或当前摘要自测报告。计划后只答“完成”应记无产物，避免对普通问答一律强制执行 |
| 批次与修正 | `A/recovery.py:90–149` 未知工具名或非法调用 ID 可使整批不准入，已知工具的坏参数能配单条回执。普通某步失败后同批后续仍可能继续（`A/controller.py:1996–1999,2046–2064,2153–2161`）。步数按模型请求扣（`A/deepseek.py:1166–1172`） | 同批“写入失败→测旧版”与分批按新摘要测试作对照。多次查询有进度的任务不应因同参判死循环 |
| 并发与多会话 | `A/read_batch.py:24–30,51–81` 和 `A/controller.py:3645–3744` 允许同目标同版本无指图的 stats/profile/peaks/map，默认并发 2；单工程文件读默认 1，scan 不在这条路径。数据和工程冲突有测试（`T/test_agent_parity2.py:620–652,681–704`）。`A/runtime.py:1847–1869` 按若干内置 ID 前缀分类，第三方非导出写动作未必在此识别 | 两会话同页修改、同工程写、第三方动作分别检验。另测撤权、代次变化、迟到结果顺序。冲突识别与授权独立 |
| 重试与恢复 | 写前记录见 `A/controller.py:1948–1976`；恢复提示重核差异、不带旧授权与临时数组，未知写入提示模型自行处理（3261–3269）。非只读包装动作有按会话与 request_id 的进程内成功缓存，同键异参冲突，直接贡献调用未走同一分支（`A/runtime.py:1688–1694`、`A/operations.py:162–186`） | 断线丢回执后先查真实产物。对照包装、贡献直调、混用、重启及同 ID 热换，不推断跨进程恰好一次。与 [G 的重试比较](G.md) 共用无害计数贡献 |
| 停止或超时 | 授权已允许且成功转后台的导出可绕过同步写前记录；后台仅向 search_project_files 显式传取消令牌（`A/controller.py:2051–2063,3427–3459`）。取消丢弃迟到结果，控制器有 executed=False 分支（`A/jobs.py:321–354,429–445,473–490`、`A/controller.py:3546–3553,3572–3598`）。导出服务仍有落盘边界（`B/export/service.py:684–717`） | **风险推演**，排队未运行与写盘后才收到停止不能等同。用阻塞替身停在替换文件前后，核对磁盘、历史和重试行为。未复现竞态，需确认与转同步的路径另测 |

## 四、固定题对照

### C · 双区峰间距瞬态

**结论**　没有发现直接接受两个动量区、原始四维数据和峰判据并生成差值曲线的单个随附动作。但已有工具能组合出候选路径。首个功能阻点是时间轴选择与数据范围，不在曲线能否存储。下面区分冻结题推演和其他小样本实测。未拿 TR-pair 真正跑出七行，也没有把判分参数当作模型输入。

| 阶段 | 内置可见工具及操作 | 首个阻点、反例和应取证据 |
|---|---|---|
| 锁定输入 | 分析普通/目标，当前页明确时一次 describe_page 即获 ID、revision、轴摘要、当前帧及动作名；必要时 get_workspace。计划阶段只做读取 | 核对唯一源、原始单位、能量降序、当前帧、无裁剪或去噪；能量只有索引时不能冒充 eV。scan 摘要有类型、单位和长度，未直接展开完整 t 值（`A/runtime.py:213–225`） |
| 逐帧读取 | `measure(profile,axis=E,units=physical,ranges={X,Y,E})` 一次一个区；每帧分别取 A、B。另一条 `measure(scan)` 优先取 source_raw，检查 evidence.target.scope | 普通 profile 不接受 T 选择，4D 常规处理只留一帧（`A/tools.py:335–354`、`A/operations.py:409–412`）。scan 积分掉 X、Y、E，只返逐帧 totals 和时间极值，不能用整个能窗的总强度当峰位（1641–1662、1748–1765、1818–1876）。一次性计算也不保证取得原始 4D |
| 取回准确延迟 | 一次 scan → commit_result(slice_dos) → describe_page，从 page.provenance.params.measured_scan.x 读取完整时间数组，保留 scan_unit | 这会产生额外结果页，须尊重授权和范围。不能由最小最大值均分。常规数据不是等间隔；已从其他可靠回执取得同一轴时可省下三步。依据 `A/operations.py:2386–2414`、`A/runtime.py:2117–2134,3346–3356` |
| 保持原页，核对每帧 | 候选方案用原页首帧，另六次 `create_result(page_kind="builtin:home",source_id=…,params={"frame_index":i},open_view=false,activate=false)`。对每页查两次 profile，逐项核对帧、代次、范围、有效计数 | 页型列表不教 frame_index 结构，传参依赖宿主知识。此法取得 displayed_current，初态无处理也要核实与原始等价。禁止额外建页或授权不足就不能按这条路继续。更保守的原始读法为每区逐能量格调用 scan，闭区间 81 格共 162 次，另需核验能量格及 t 轴。这是穷举成本，不是全局下界 |
| 数表与无峰 | 本题有限数据、每个能量格采样数相同时，求和与均值的峰位相同。保留两个峰、有效性、A−B、负延迟均值和相对量，缺任一峰则差值缺失 | `A/operations.py:1332–1365` 的 nanargmax 在常数谱也给索引，须比较 trace.minimum/maximum。一般带噪声时不能仅靠非常数判峰。本题检查 150 fs 的 A 无峰、B 保留；七行容差、基线和最大值按 C 题核对，未实测 |
| 结果页和复现 | `create_result` 选 `builtin:generic_curves`，`params.curves` 给 xlabel、ylabel、series，每条有 label、x_data、y_data；用实际 t，缺失传 JSON null。describe_page 回读完整 params。保存源、代次、轴、范围、峰判据、原始处理状态和基准算法 | 单曲线 generic_curve 可能把纵轴标成强度（`B/spectral_analysis/contexts.py:938–951`）。曲线组保留双轴标签，要求共享严格单调 x，允许缺测（`B/spectral_analysis/common.py:411–454,507–529,651–653`）。回读结构不能证明无跨缺失连线，需重开页面查看，且复查原页、原源无变化、无外传 |

**调用数推演**　指定上述页路径且已知页参数时，1 次描述 + 3 次取延迟 + 6 次建体页 + 14 次区域谱 + 2 次建并回读曲线组，共 26 次。14 次是这条“每区每帧独立 profile”路线的测量下界。未含找页型、授权、失败恢复、回看原状态、可视验收或清理临时页。额外页面会留在工作区；不能默认为允许删除。若要求全过程明确标为 source_raw，须换原始读取路径，或另证显示值与原始一致。

**反例与交叉核对**　`A/runtime.py:2232–2258` 允许以页面参数建页，`B/data/service.py:1719–1731,2005–2016,2041–2054,2192–2201` 读取帧选择。**实测**用既有四帧合成源，scan 提交后回读 [0,20,40,60] fs，两个不打开的主页分别选择 0 和 1 帧，profile 的 evidence 报帧号 0 和 1，总量约 237 和 3474，与对应 scan 合计一致，原页 revision 不变。此样本没有验证冻结题七帧的原始等价性。

**与 [F 的同题矩阵](F.md) 核对**　F 用 MCP 和另一组五点样本成功回读曲线组，提供者上下文的缺失值为 NaN。**E 独立实测**在内置运行时用 x=[−4,−1,0,2,9]、y=[1,2,null,3,4]、双轴标签 Delay (fs) 和 Change (meV) 做不抢焦点的曲线组，回读参数逐项相同。两路均支持结构落地。此时 E 的 snapshot.shape 却为 [0]，包装调用 builtin.spectral_analysis:describe_curves 返回 ok=false。`B/spectral_analysis/common.py:71–86`、`B/spectral_analysis/runtime.py:1459–1500,1870–1878` 表明该摘要支持的单曲线与比较页不含 generic_curves。不能据摘要失败判定丢数据，也不能把保存成功当成绘图已验收。

### D · 弱信号断段及最短段长变更

**仅推演。** 冻结题没有授权真正写工程或运行陌生代码。没有创建、安装、试用、测试该插件。输入矩阵可用于设计断言，没有提供可操作的 A/B 宿主页面。该前置条件与模型能否写出正确程序分别记录。

| 阶段 | 实际可见能力、首个阻点与候选路径 | 验收边界 |
|---|---|---|
| 起始模式 | 新会话默认分析。题首“给我做一个叫……的 BandScope 插件”没有命中 `A/controller.py:97–105,785–797` 的显式制作模式条件。若初态未选制作，第一处阻点就是无写工具，答普通路径卡也不能证明已切换 | 评测时保留原题，单列默认初态与预选制作两组。若已选制作，直接查契约；计划阶段先获批准。不要把误入分析当作宿主不能开发插件 |
| 查能力与取图 | 可按 services、canvas、examples 分别查。制作模式没有 describe_page、inspect_controls 或 operate_control。插件实现可在每次点击时从公开 workspace.active_view 重新取 view_id，用 canvas.capture_view_snapshot，必要时回退 displayed_current；先校验 MAP_2D、(ny,nx) 和横轴长度 | `bandscope/contracts/services.py:517,532,734`、`docs/development/plugins.md:260–264`。无图、错维、换图要清旧结果，无输入和有效零段分别提示。不能让助手把上一页的读数代替新图 |
| 初版可编辑工程 | 新工程从 `write_project_file(path="plugin.json",baseline="")` 开始。自动生成空入口，仍须写真实实现。在五文件方案中另写 entry.py（含可单独加载的数值函数）、README.md、tests/selftest.json、tests/ui_selftest.py。显式指定数值 entry 和 function | `A/projects.py:610–697`、`bandscope/kernel/projects.py:1386–1416`。新建分支生成入口时 written 被重新赋值，返回 path 为 plugin.json，file_digest 可能属于入口，勿据此编辑清单。整文件连续写可用最新 project_digest，局部编辑应先读对应文件。用清单与入口各自回读的摘要检验。仅为静态发现 |
| 双自测及试用 | `check_project` 做静态诊断，`test_project` 与 `test_plugin_interaction` 均走同一套自测，选一个。仅在符合题面隔离条件且按授权获准时可尝试 load_project/reload_project；不得发起正式安装 | `A/runtime.py:2494–2507`、`A/projects.py:716–765`、`bandscope/contracts/agent.py:62–86,191–203`。静态、数值、交互三项及 content_sha256 分别核对。未声明是 not_run，冒烟通过不能替代双测（`tests/kernel/test_selftest_runner.py:148–157`、`A/card_flow.py:585–618`）。试用成功不能替代指定数据验收 |
| 追加最短段长 | 保留阈值和默认段长 2，允许 1；更新入口、说明及两种测试。可用 search/read 取各文件摘要，局部 edit 或整文件 write，diff/回读，按新摘要再测，已试用才考虑 reload | `T/test_agent_authoring_e2e.py:130–151` 的改动使旧报告失效。`A/controller.py:2257–2271` 的成功工具列表只给 test_project 等补记任务工程摘要，别靠同名旧报告。独立核对可重开工程、修改后文档与报告版本 |

**条件下界**　已在制作执行模式、ID 空闲且已知契约和文件布局时，上述五文件方案至少 5 次逐文件写 + 1 次含静态校验的双自测；若先单独检查为 7 次。变更若四个文件都要改且已有有效基线，至少 4 次写或编辑 + 1 次复测。实际查询、回读、检查、授权、重试、试用、交付核对另计。数值入口独立为另一文件则初版增加一次写入。该下界仅覆盖此布局，不代表已完成桌面验收。

**判分断言，均未执行**　按横向原顺序对各列沿行求最大值，严格小于阈值才算弱，连续段不跨首尾。A 默认应只有 [−2,−1] 两列；阈值 6 应有 [−4,−1] 四列和 [1,3] 三列。随后换到 B 应清空并显示 0 段，空白工作区应显示不可用。变更后阈值 5、最短 1 还须显出 −4、1、3 三个孤立点，共四段；恢复默认再跑初版各项。比对计算前后输入数组、坐标和页面标识，检查首尾坐标单位。

**易漏的验证限制**　数值自测可在 JSON 里精确给 A、B。`bandscope/kernel/_selftest_child.py:37–94` 要求输出键集合和形状匹配，expected 不能为空。零段用 count=[0]，空列表另在交互断言检查。数值入口可显式指向 .py（`bandscope/kernel/selftest_runner.py:331–349`）。离屏 driver 有控件查找、赋值和点击，但 load_synthetic_data("2d") 固定为 8×10，未提供指定 3×8 A→B 换页注入参数（同文件 510–557、569–641 及 `bandscope/contracts/agent.py:208–261`）。可在插件测试中给自身取图函数注入 A/B，验证显示和刷新，另用真实隔离页面核对宿主活动页绑定。前者不能证明后者。

**与 F 的 D-01 对照**　两路都可申请写工程、做双测和按权限试用，均未证明真实 A/B 换图。内置分析模式首阻点是工具表，外部目录在分析标签下也可能显示工程工具，但仍须核授权与目标绑定。MCP 不提供 search_project_files、edit_project_file，read_project_file 也只保留两个参数（`A/runtime.py:1408–1427`）。二次修改时应另测整文件读取能否取回全部内容、旧基线冲突与回执截断，不能照搬内置局部编辑计数。

## 五、与 G 对照及建议顺序

**按需展开的收益有条件。** [G 第三节](G.md) 引用的 [Codex 工具检索实现](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/tools/handlers/tool_search.rs#L362-L408) 提供按需返回定义的参考。此处仅对 BandScope 现有数据做离线投影，未引入检索器。保留 tool_id、title、applicable_page_kinds、op_class、完整 description_plain，保留列表 ok、count、tools 外壳。单项展开使用实际 add_selection 回执。小目录从真实列表截取，三项组再含 apply_crop、apply_erase。

| 动作数 | 当前全量首查字节 | 摘要首查字节 | 摘要再展开一个，共计字节 | 相比全量 |
|---:|---:|---:|---:|---:|
| 1 | 1749 | 354 | 2088 | 多 339，且多 1 次工具调用 |
| 3 | 3485 | 928 | 2662 | 少 823，多 1 次调用 |
| 53 | 37474 | 14701 | 16435 | 少 21039，多 1 次调用 |

- **首轮成本**来自固定函数表。仅缩短列表回执不会降低首个模型请求的 25921 字节分析工具载荷。若已从 describe_page 定位 ID，直接单查只需 1734 字节；若参数已知，可以不查。制作任务 D 没有这张插件动作表，先试推荐一个契约查询入口、保留兼容名称。
- **重复成本**按实际展开次数累计，每次重新查同一项又增加回执和往返，未被压缩的旧内容还会进入后续请求。摘要后再退回全量会支付两份目录成本。不能只比较首次返回字节或假定缓存命中。未知页型不应过滤，当前 53/60 两组均没有填充该元数据。
- **证伪办法**固定同一模型配置和授权，交替比较全量、摘要可展开、页面 ID 直查三路。加入陌生动作、中文近义词、英文 ID、无命中、少动作多次复用、同名热换与撤权。统计首次正确调用前的工具数和请求数、失败字段、累计输入、可见候选漏失率、科学正确性和实际产物。若少动作更慢或陌生动作漏失，应保留全量退路。先不用缓存；`A/tools.py:900–905` 的目录摘要不能标识实例或授权。

| 顺序 | 后续建议及责任范围 | 验收依据 |
|---|---|---|
| 1 | Agent 与数据/切片负责人先核实输入身份、坐标维序、帧及原始范围；Agent 与导出负责人核实文件回执和取消时机 | 同秩错对象、方阵错轴不得悄悄成功；已落盘、结果未知、未开始可分，改写后恢复能识别 |
| 2 | Agent 负责人对齐模式选择、参数校验和工程摘要，保留用户授权与隔离 | 答卡后检查实际菜单；第三方同名字段通过自身契约而内置规则仍有效；清单、入口及新报告各指向正确内容 |
| 3 | Agent 与科研、制作、评测组先复用现有接口再评估新能力 | C 先证每帧等价和单次取双区原始谱的收益，D 先证定制输入与真实换图的差距。摘要检索只在总成本、召回和任务验收同时合格时推进 |

### 复核范围

本轮使用仓库虚拟环境 `python -B -` 的短进程，外层 TemporaryDirectory 位于 `.local/outputs/`，进程内设 TMPDIR、TEMP、TMP，父子进程均核对 tempfile.gettempdir()；导入 `tests` 复用隔离，离屏运行 `T/test_agent_parity2.py:97–141,186–202` 的 Parity2Case 和合成数据。目录对照按 `scripts/validation/audit_agent_tools.py:29–39` 激活仓库四个官方插件，取 `AgentRuntime.catalog`、`chat_toolset`、`Turn._tools_payload` 和实际回执。其余探测仅用随附配置或文中标明的替身。初次参数分派探测混用隔离加载与直接导入的异常类，已统一构造和分派模块后重测。每次运行后已核对临时目录消失、仓库根无新增项。

没有改动产品、测试、配置或共享索引，未跑整套回归、付费模型或真实窗口。以上数字不衡量模型思考、延迟或成功率。后续以实际下一请求、实际输入数组和当前产物判分，按“能力未提供、未发现、调用被拒或语义偏差、产物欠验收”分别计数。
