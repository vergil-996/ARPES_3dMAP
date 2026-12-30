# F　BandScope MCP 与外部 AI 生态

[总计划](../bandscope-parallel-exploration.md)的证据附件，基线 `main 7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，BandScope 2.2.2（`bandscope/app_metadata.py:11`）。除另标路径，源码行号相对 [bandscope/builtin/agent/](../../../bandscope/builtin/agent/)，测试相对 [tests/builtin/](../../../tests/builtin/)。**实测**指隔离合成工作区或指定测试，**静态**指源码与断言，**官方**指对应版本的规范、源码或滚动文档，**待验**指尚未跑通的推断。以下先保留独立判断，末段用 [C v1](C-task.md) 与 [D-01](D-task.md) 对照。未运行真实客户端、模型、安装包、陌生插件或固定题，不推断模型表现。

## 独立初判

外部调用沿 `start.py:10–14 → mcp_bridge.main → WindowBridge → Protocol.receive → McpSession.call → AgentRuntime.execute_tool` 进入同一运行时，绕开内置对话控制器。**第一优先是让用户知道谁可以操作哪个工作区，并让回执可以信任。** 目录成功、用户同意、工具完成、客户端收齐、科研结果成立是五件可分别失败的事。

| 同一操作 | 内置对话 | 外部 MCP | 判断和证据 |
|---|---|---|---|
| 找合适的工具 | 按工作模式、计划、视觉、问答与工具能力裁剪，插件动作主要通过列举、描述、调用三个工具进入 | 一次列出内建目录减两项，加已加载贡献。按含冒号的原名直列，另有包装入口 | **实测** 纯随附内核，默认 `toolset("analysis")` 25、`toolset("authoring")` 23，MCP 92 项，其中 49 项含冒号。后者 tools 数组以 Python 默认分隔符和 UTF-8、`ensure_ascii=False` 序列化为 59,579 字节。仅为目录体积，客户端可能延迟加载。见 `controller.py:685–704`、`tools.py:803–897`、`runtime.py:1373–1427` |
| 分析与制插件分工 | 工具随模式收窄，制作可搜索、分段读和局部编辑 | 配对对象写着 analysis，仍列出整文件写删、自测、加载、一次性计算和交互工具。明确排除搜索、局部编辑，文件读取只接受工程与路径 | **有意收窄**有三层校验，见 `mcp.py:96–118`、`tool_dispatch.py:109–150`、`runtime.py:1499–1548`。**实现差异**为模式字段没有生成外部白名单，不能把可见理解为已授权 |
| 询问、试用和导出 | 控制器处理卡片、用户选择与批准重放 | 交互类可返回 `interaction_id` 和 `confirmation_required`。协议没有提交选择的方法，图像询问独立，导出要有已选本机目录，已存在文件拒覆 | `tool_dispatch.py:210–258`、`runtime.py:1611–1655,2295–2326,2353–2385`、`controller.py:2560–2567,2783`。客户端的工具许可不会自动变成 BandScope 的确认。保留用户选项、安装与切换核心提供者的人工边界 |
| 测量、看图、提交 | 同一测量引擎，视觉关闭会剪掉看图及图像参数，任务可临时获新页面访问权 | 临时证据有连接归属，图像逐次确认，任务派生授权限内置。外部客户端负责选工具、查返回值、核对科学含义与完成条件 | `tools.py:826–844,874–881`、`runtime.py:803–838,866–933`、`operations.py:2243–2268,2368–2385`。复核不支持时仍可带争议标记提交，不能按成功位宣称物理结论成立 |
| 长操作中止或重试 | 控制器可延后执行、跟踪和处理迟到结果 | 桥逐行同步调用。未见通用的远程作业提交、取最终值、按请求中止或重放契约 | 见 F3。**实测**同一写入编号可新建两个空视图。不能按工具有 `request_id` 就自动重试 |

### 复核方法与边界

- **实测** Windows，仓库虚拟环境 Python 3.12.10，离屏，未接模型。执行 `test_agent_plugin.AuthorizationAndToolTests` 的 `test_local_stdio_mcp_protocol_bridge_and_bootstrap_handler`、`test_local_stdio_mcp_bridge_subprocess_roundtrip` 和 `test_agent_evidence_and_review.AgentEvidenceAndReviewTests.test_s9_isolation_mcp_reconnect_and_compaction`，3 项通过。前两项见 `test_agent_plugin.py:785–941`，一个手工传入配对回调，一个从仓库目录直接起 Python 子进程调用桥 `main`，均用 2025-06-18、auto；拒配用例注入返回空的回调。第三项 656–690 使用两个同名会话对象，验证旧测量引用不可复用。
- **补充实测**复用该类的临时内核夹具，移除测试自带的批准回调，创建分析会话 A。内存中以 `WindowBridge._authorize/_report_tool` 接 `Protocol`，连接该协议对象后用 `receive` 依次探测、握手、列举、调用、切换会话和撤销。在新夹具中以无源小页复核数据。下面的授权、目录和曲线观测来自此层，不代表真实客户端、跨进程时序、窗口像素或远端模型验收。
- 运行前读[开发与测试](../../development/testing.md)，每次由外层进程在 `.local/outputs/` 下创建独立临时目录，父子进程核对 `tempfile.gettempdir()`，隔离设置、工程根与缓存，退出后仅回收自建目录。所有已启动的探测均确认清理，根目录无新增残留。仅文档交付，未跑全量与发布链。

## F1　版本与客户端兼容性

### 能够协商的版本

`mcp.py:6,17–76` 为手写 JSON-RPC。带 ID 的 `initialize` 需要对象型 `clientInfo`，取其自报名称，支持列表中的版本就回显，否则返回 2025-11-25。服务自报 `bandscope/1.0`，仅声明 `tools.listChanged=false`。需再收到无 ID 的 `notifications/initialized` 才能用工具，`ping` 可提前调用。服务标识版本、应用版本、协议日期应分别记录。

| 官方版本 | 行为、反例与验收 |
|---|---|
| [2024-11-05](https://modelcontextprotocol.io/specification/2024-11-05/basic/lifecycle) | 在列表内，仅确认代码能回显。未验证旧 SDK、旧工具 schema 或严格生命周期检查 |
| [2025-03-26 基础协议](https://modelcontextprotocol.io/specification/2025-03-26/basic#batching) | 要求能接收 JSON-RPC 批。代码 18–28 行将非字典改为空字典，数组会得单个 `-32600`。这是该版的明确缺口，单条成功不能证实兼容 |
| [2025-06-18 变更](https://modelcontextprotocol.io/specification/2025-06-18/changelog)及[工具错误分类](https://modelcontextprotocol.io/specification/2025-06-18/server/tools#error-handling) | 取消批处理。手写子进程确实通过列举和读工作区。未知工具、非法参数的协议错误与业务错误分开，未覆盖原厂客户端 |
| [2025-11-25 生命周期](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)及[工具](https://modelcontextprotocol.io/specification/2025-11-25/server/tools) | **实测**内存握手成功。未知工具等请求问题可以是协议错误；工具输入格式或值域错误应走可供模型纠错的 `isError`。当前所有 `invalid_arguments` 均映射到 `-32602/error.data`，协议错误未必送达模型。普通失败走 `isError=true`。工具名建议 1–128 位、字母数字及 `_-.`，冒号不在建议集内，属 SHOULD 级互操作风险。文本 JSON 与 PNG 是可用表示，未声明输出 schema 时不能因没发 `structuredContent` 判不兼容 |
| [2026-07-28 变更](https://modelcontextprotocol.io/specification/2026-07-28/changelog)、[版本机制](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning)及[stdio 回退](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio#backward-compatibility) | 调研时官方 latest 指向此版。逐请求 `_meta`、必需 `server/discover`、目录缓存字段，与旧握手不同，Tasks 已移为扩展。**实测**首个含现代版本与能力元数据的 discover 得 `-32002 Not paired`，同一协议对象再走旧握手成功。仅新版路径不通，双栈可将非现代错误识别为旧服务。不可仅把日期加入列表，也不可断言所有新客户端都不能用 |

建议以固定版本客户端的小型离线转录作准入证据。先覆盖探测回退、批处理声明、错字段和越界后模型可见的错误，再看是否支持现代协议。若加新版，发现可与授权拆开，按本机窗口及连接保护实际调用，目录对权限敏感时使用私有缓存范围和明确有效期，禁止借协商隐式扩大权限。

### SDK 与真实客户端要求

这些是**官方源码或说明，均待实际联调**。SDK 的代码路径不代表某个客户端必然选用该 SDK。产品文档按查阅时网页记录，未锁定安装版本。

- [Python SDK v1.26.0，ClientSession.initialize](https://github.com/modelcontextprotocol/python-sdk/blob/v1.26.0/src/mcp/client/session.py#L136-L182) 发送旧式初始化、验返回版本并通知 ready，[会话错误分支](https://github.com/modelcontextprotocol/python-sdk/blob/v1.26.0/src/mcp/shared/session.py#L267-L283)会将协议错误变为异常。对照 [Python SDK v2.4.0 的版本选择](https://github.com/modelcontextprotocol/python-sdk/blob/v2.4.0/src/mcp/client/client.py#L352-L361)，分别验 auto、legacy 和指定现代版本。另据 [TypeScript SDK v2.6.0 客户端](https://github.com/modelcontextprotocol/typescript-sdk/blob/v2.6.0/packages/client/src/client/client.ts#L1135-L1178)及[探测错误分类](https://github.com/modelcontextprotocol/typescript-sdk/blob/v2.6.0/packages/client/src/client/probeClassifier.ts#L216-L245)，应测独立探测子进程退出与正式连接之间的时序。桥单连接可能影响快速接续，尚无冲突实证。SDK 链接由 F1 核对，汇总时二次网络读取失败。
- [Codex CLI 官方配置](https://learn.chatgpt.com/docs/extend/mcp?surface=cli)使用 `[mcp_servers.<name>]`、`command/args/cwd`，启动与调用默认 10/60 秒，支持工具筛选、结果预算及缓存目录后延迟启动。要区分看见缓存、建立连接、完整收到结果。只允许通用包装工具并不等于只允许某个插件操作，实际操作仍由宿主判权。
- [Claude Code 官方 MCP 说明](https://code.claude.com/docs/en/mcp)区分项目文件中的 `mcpServers` 与 `add-json` 接收的单项配置，并有自己的启动、调用和空闲超时。对照 [VS Code 的命令接入与信任确认](https://code.visualstudio.com/docs/agent-customization/mcp-servers)，不能假定剪贴板内容可通用。短期窗口目标不应进入团队配置。
- **实际入口差异**。对话框复制固定 `python` 加相对 `start.py` 的 JSON，设置页复制不带解释器的相对命令。文档另写冻结版 `BandScope.exe`，两处复制未见相应分流（`dialog.py:3455–3479,3498–3506`、`runtime.py:2979–3002`、`settings.py:1043–1069`、[使用说明](../../development/agent.md)第 84–96 行）。建议按实际构型给出绝对可执行文件与参数，按客户端转换配置。验收从非仓库工作目录、含空格路径、无系统 Python 的冻结环境开始，覆盖标准流重定向（`mcp_bridge.py:124–161`）。仅支持能在同一本机环境启动适配器并抵达本地 IPC 的宿主，纯远程 HTTP 客户端无直接入口。

## F2　科研数据如何离开窗口，又如何核验

### 独立案例　把体数据投到二维，再取逐行积分

1. **定位和选择。** 用 `get_workspace → describe_page` 核对源、页、视图、`revision`、数据代次、轴顺序、物理单位与选区。显式传目标，省略会退到会话绑定或当前显示（`runtime.py:1227–1243,2064–2134`）。`available_actions` 列的是贡献全集，没有逐项验证当前页适用性。`list_plugin_actions` 只列贡献，`describe_plugin_action` 还会返回内建声明，甚至可能描述 MCP 不开放的参数，调用应以当前工具表和分发校验为准（`runtime.py:2393–2420`）。
2. **数据与图像分流。** `measure(map,axis=E)` 沿 E 求和，返回形状、统计、证据和临时 ID。完整矩阵保存在运行时，`preview` 校验归属、版本与代次，默认给摘要。请求图像时，`observe_plot` 或 `preview(image=true)` 经本地询问，协议在文本 JSON 外追加 base64 PNG。图取不到时可变成仅有 `image_unavailable` 的错误，报告回调发生在取图之前。工具已记录成功不能证明收到图（`operations.py:1392–1426,1551–1582,2243–2276`、`mcp.py:59–73,110–131`、`runtime.py:415–440`）。**实测**未挂图像回调时得到 `image_declined`。设置页仅启桥，对话框启桥才挂图像确认，停用会清掉回调（`settings.py:1043–1052`、`dialog.py:3475–3483`、`runtime.py:329,3296–3300`）。应分别验证两入口、用户拒绝、无视觉模型和取图失败。
3. **落页后再读。** `commit_result(slice_xy)` 把矩阵放进 `builtin:generic_map2d`，用返回的 `result_page_id` 再描述，勿沿用父页版本或假定已聚焦（`operations.py:2415–2488`）。**独立实测**以 `create_result` 登记同一页型，X 长 3、Y 长 2，先传 2×3 被提供者拒绝，改为 3×2 后 `describe_page` 与 `get_workspace` 均返回全部六个值，路径为 `page.provenance.params.map.data`。页参数是 (nx,ny)，渲染快照转成 (ny,nx)，轴列表仍是 (x,y)（`bandscope/builtin/spectral_analysis/common.py:457–500,736–750`）。这个实验验证回读，未跑整条投影链。
4. **插件接力。** 若另装官方示例，先令目标二维页成为活动视图，再调用 `integral_demo:analyze`。其 x 表示沿屏幕横向求和，保留纵轴，而 `measure(profile,axis=Y)` 的 Y 是保留轴。对照逐行参考和、页来源与 `plugin_analysis`，在完成或丢弃后再判。插件返回嵌套 `result.task_id`，插件取消针对当前插件任务，Agent 的 `task_status` 不接管它（`plugins/integral_demo/analysis.py:4–7,49–63`、`entry.py:267–289,310–395,431–484,520–546`，`runtime.py:1784–1798,2751–2779`，`tests/integration/test_parity_flow_7_plugin_lifecycle.py:374–405`）。该外部插件不属于 C 题初态。

**范围与代价。** 工作区对获准记录做全字段序列化，来源可能含 `file_path`（`bandscope/builtin/workspace/service.py:1092–1110`、`runtime.py:2082–2095,3346–3356`）。这会把路径、已登记结果数值带到客户端，即使未请求发图。不能推断客户端继续上传，也没有据此证明能读任意原始体。转录的超限裁剪（`sessions.py:243–256`）不裁协议出站。建议提供只含定位信息的工作区摘要，另外按归属与版本取轴、窗口数据和指定结果，回执附维序、单位、缺失掩码、大小及省略说明。先对比非方阵及大页的字节数、漏值、路径暴露和恢复能力。

**跨组反例。** [G 第三节](G.md)给出的 [OpenAI Agents SDK 46167fb](https://github.com/openai/openai-agents-python/blob/46167fb392dda864984e2097f4157a9cef588588/src/agents/mcp/util.py#L1137-L1172) 在打开结构内容选项且成功返回非空结构对象时可能只转发该对象，[VS Code 387417e](https://github.com/microsoft/vscode/blob/387417e4b756eff59b34f371f1cb90b3b6ba76e1/src/vs/workbench/contrib/mcp/common/mcpLanguageModelToolContribution.ts#L328-L392) 分别处理文本详情、结构内容和图像。这是上游源码中的条件分支。当前桥未给结构副本，不能据此报现版丢图。新增结构结果前，用同一 PNG 对比纯文本加图、结构加文本加图、字段错误、拒绝四种响应，分别观察线上报文、客户端 UI 与交给模型前的内容块。沿用现有图像单独发一次的方式，避免在结构字段再嵌图片。

## F3　配对、状态归属与故障恢复

| 用户场景 | 已核实的实现和反例 | 影响与最小验收 |
|---|---|---|
| 启用之后谁能进来 | `mcp_bridge.py:14–59,71–95` 使用本机用户访问选项、随机 24 字节目标和单一 socket，第二个连接被中止，未完成初始化也占槽。断线撤销会话，监听仍可继续。实际注册回调取 `runtime.py:3283,3310–3317` 后定义的同名方法，直接建会话，无逐客户端批准分支 | [说明](../../development/agent.md)第 44、96、120 行对一次性目标、首次批准及锁档的承诺不可作为验收依据。启桥确需本机动作，另有操作级授权。用空闲首连接、第二客户端、断线再连及双窗口验证；名称只作显示，连接身份与授权需由窗口管理 |
| 列表成功后第一条读失败 | **实测**无通用确认回调，默认 ask 下 `get_workspace` 返回 `confirmation_required` 并新增 1 条待确认；同连接窗口改 auto 后读成功。见 `entry.py:236–245`、`auth.py:38,70–82`、`runtime.py:1443–1448,1471–1489,1611–1655`、`bandscope/contracts/agent.py:56–105` | 未见外部专用批准与重放闭环。建议单独呈现配对范围和逐次审批，连接权限以批准上限与当前更严策略的交集计算。验收拒绝、降档、升档、过期审批，不能靠升档让客户端可用 |
| 会话切换、撤销来源、换目录 | `mcp.py:82–94,116–118` 保存当时会话 ID、来源列表与空目录。执行查会话当前勾选和窗口目录，未初始化来源表时不按该表过滤，初始化为空集则会过滤。空会话 ID 解析到当前活动会话。勾选变化会更新约束，不自动撤销连接（`runtime.py:753–769,889–933,961–979,1162–1185,1227–1230,2295–2326`） | 固定分析字段、固定来源列表都不能单独证明有效范围固定。显式撤销来源仍能阻断相应目标。需要用两个合成来源、未选和空选、两个目录、无活动会话配对逐项断言，审批后、写入前再核对 |
| 会话归属和记录 | **实测**一次成功读在 A 产生两条 `origin=agent` 的内存记录，切换到 B 后原连接一次读，A、B 各增一条。直接撤销后列表得 `-32002`，状态仍列一个客户端。分发按绑定记录，报告再按活动会话记录，默认来源为 agent（`runtime.py:1587–1594,1713–1747,2979–3002,3319–3321`、`mcp_bridge.py:61–69`、`sessions.py:243–263`） | 不能从两条日志推断执行两次，持久保存未验证。建议每次仅按原会话记一次、标记外部来源和连接、区分执行与交付，并剔除失效客户端。另有窗口级列会话摘要、新建会话贡献（`entry.py:104–114,171–193`），应独立确认授权范围 |
| 关闭、超时和取消 | `close_session` 撤销登记对象，普通对话框关闭可收起或保存，并非总会停止桥。停桥关闭监听和 socket，运行时关闭调用停桥（`runtime.py:455,533–565,3296–3308`、`dialog.py:1507–1542`）。读循环同步，3 秒仅是 IPC 建连超时，未映射取消通知或发进度（`mcp_bridge.py:97–121,159–193`、`mcp.py:29–32`） | 客户端超时或断开时工作可能已开始。建议分别返回排队、已开始、终态和无法判定，按状态查结果，未获确认前不能称已取消。验 UI 卡顿、关窗、断线与迟到结果，不把内置任务机制当 MCP Tasks |
| 旧结果和旧任务 | 同名重连也产生不同 `caller_id`，临时结果复用被拒，已有测试通过。后台任务查 `jobs.get`，有归属字段时才逐项核对，`snapshot()` 无最终结果。控制器部分提交未传 caller_id，批任务另有传入（`jobs.py:180–199,227–259`、`runtime.py:2751–2779`、`controller.py:3454–3457,3790–3798`） | 不宜宣称所有作业按连接隔离，也没有证实能枚举其他作业。覆盖同会话异连接、空归属、到期句柄与插件任务四组，区分查询权限、停止权限、最终值交付 |

### 直调与包装的重试差异

**交叉实测**沿 [G 建议](G.md)选择随附的低副作用动作 `builtin.agent:open_blank_view`（`entry.py:82–87,141–151`）。独立空工作区、同一 MCP 协议对象、auto、初始 0 个视图，逐次更换 JSON-RPC ID。不是在用户窗口执行。

| 依次执行 | 观测到的视图总数 | 可据此判断 |
|---|---:|---|
| `run_plugin_action`，参数 `activate=false`，同一业务 ID 重复两次 | 1 → 1 | 第二次成功复用 |
| 保持业务 ID，把参数改为 true | 1 | `request_conflict`，没有新增 |
| 改用贡献原名直调，原参数 false，连续两次 | 2 → 3 | 直调 schema 只有 activate，不能携带相同包装业务 ID，改变入口会再执行 |
| 另起空工作区，`manage_view(new_blank)` 同 ID 同参两次 | 1 → 2 | 具备业务 ID 字段也未统一去重 |

- **机制**。两条贡献路径都按真实贡献授权。只有包装设置 `plugin_request`，非读按会话加业务 ID、工具和参数摘要缓存成功回执。直调直接 invoke，插件可以自做去重。`manage_view` 直接开空视图。另有提交、控件及选区分析走运行时缓存，整文件写、导出有不同的基线或存在性检查（`tool_dispatch.py:153–195`、`runtime.py:1676–1695,2157–2158,2232–2261`、`operations.py:162–186,2490,2719,3139`、`projects.py:602–638`）。桥复制 history 的代码无法证明这些缓存可跨进程恢复。
- **界限与建议**。实测只涵盖该贡献同连接串行调用，未测断线丢响应、跨会话复用、插件热换和重启。保留兼容入口，优先推荐以原始插件 ID 作参数的稳定包装，明确每个动作的重试语义。借 [G 的桌面案例](G.md)区分未开始和已开始后失联，遇到未知先按产物、版本或任务核对。先测试三种可能被规整成同名的标识、缓存旧目录和禁用插件，避免仅靠替换冒号产生碰撞。

## 同题交叉复核

与 [E](E.md) 比较时，双方都只获得冻结任务允许的输入。下表判定当前**能走到哪一步**，未将评测方隐藏参数或答案作为模型输入。分别记录首次阻断、成功后可核验的证据、额外授权及是否改变原状态。

### C v1　双区峰间距瞬态

| 环节 | 内置路径与外部可见性 | 会话允许与可送达 | 能验收什么 |
|---|---|---|---|
| 输入保密和来源 | 两路有工作区、页面描述、测量。内置要查接收方，MCP 客户端自行决定是否再转给远端 | 题面没有外传授权。先确认客户端、推理和记录都符合本地处理要求，并核对源与操作已授权。旧版握手不声明实际模型去向。无此保证时止于说明方案，不能用真数据试连接 | 仅本机传输不能证明无外传。若 ask 未能承接确认，甚至首次读就阻断。记录输入初态与权限，不给任何一方额外文件读取或模型工具 |
| 真实延迟轴 | `measure(scan)` 沿空间和能量求和，给每帧 `checks[].total`、范围和单位。描述中的扫描轴只给类型、标签、单位和长度 | 两路可尝试对所选单区做一次独立 scan，若前面没有完整延迟向量，获准后 `commit_result(slice_dos)` 并读新页 `provenance.params.measured_scan.x`。这是额外派生页，必须标明用途。普通 scan 回执不足以重建不等间隔轴 | 静态见 `runtime.py:213–225`、`operations.py:1641–1662,1746–1765,1818–1876,2386–2414`。核对帧数、顺序、单位、来源与变换，不能用行号或最小最大值插出时间。未实测该题扫描页回读 |
| 双区逐帧取谱 | **修正初判**。据总指挥转达的 E 组实测，可以在不聚焦的新体页指定帧后读不同 profile。两路均列出 `create_result`、`describe_page`、`measure`。用同源 `builtin:home`、`params.frame_index`、`open_view=false`、`activate=false`，每页单独验帧与版本。已核实首帧可复用 | 建页属敏感操作，有副作用，非纯只读。其余六帧需额外页。每帧各区一次 `profile(axis=E, units=physical)`，用题面三个物理范围取样，合计 14 次 profile 是候选算法调用量，非实测步数。给每次显式页 ID，核轴顺序、实际范围及样本数 | `bandscope/builtin/display_controls/home_page.py:89–111,667–703`、`bandscope/builtin/data/service.py:2041–2055`、`runtime.py:1291–1323,2232–2254`。E 的反例排除了必须改原页的推断。外部逐帧执行、旧页前后快照和额外派生页管理待验 |
| 求峰、断点与零点 | `profile` 保留 E，沿其余轴求和。仅当窗中每个 E 的有效动量点数相同且非零，求和与平均的最强峰坐标才等价 | 按区检查真实样本、单位、递减 E 以及 `trace.minimum/maximum`。平谱也会被 `nanargmax` 选出坐标，先按无可辨峰处理。样本不等或信号不清时要取更完整证据。保持两区独立状态 | `operations.py:1332–1366`。只用两峰有效行求 A 减 B，以负延迟均值归零，再在非负有效行找最大上升。按 C 评分表逐行核对、保留单区有效峰。回执里的半高范围或单个峰位不能证明存在峰 |
| 变化曲线与复做 | `commit_result` 的临时曲线限既有测量，不能直接提交任意差值。可用 `create_result(page_kind="builtin:generic_curves")`，`params.curves` 给 xlabel、ylabel、series，每条含 label、x_data、y_data。单曲线页默认强度纵标，不宜直接套用 | 两路可见，参数自由对象接受 null。页型列表不含创建参数范例。时间用原值，纵轴标差值单位，缺测填 JSON null，附来源、版本、范围、计数、峰判据、基准与处理条件，另保留可复查表格 | **F 独立实测**用无关的五点 `[-2,0,1,3,6]` 和 `[1,2,null,3,4]`，协议建页、描述回读保留原值与双轴标签，提供者计算上下文缺失处为 NaN。绘图将原向量交给 plot，实际断线、重开、固定题数表及原状态仍待验 |

**与 E 复核。** [E 第四节](E.md)在另一份四帧合成源实测取回延迟，未打开的两个主页分别读到第 0、1 帧，积分量与对应 scan 一致，原页版本不变。E 还独立回读了带缺失点的曲线组，此时快照形状为 `[0]` 且插件摘要失败。应从页参数和实际绘制分别验收。依 E 的相同假设，外部也可推演出 26 次业务调用（描述 1、取轴 3、建页 6、测量 14、落页回读 2）。这不含握手列举、审批、额外帧描述、恢复、原状态核对和视觉复验。尚无实测调用成本对比。额外派生页会留在工作区，不能默认删除。

**反例和边界。** `runtime.py:2277–2293`、`tools.py:42–80,556–564` 及 `bandscope/builtin/spectral_analysis/common.py:411–454,632–653`、`contexts.py:938–965`、`providers.py:646–676,1232–1252` 支持上表曲线落地。应优先让页型声明创建参数与一个最小范例，不必为本题新增固定求峰工具。若只给只读授权，可比较分区逐能层 scan 后汇集空间积分的代价，仍须取得完整坐标并获准创建最终页。题意中的原始值也需核对，`source_raw` 默认路径仍可应用源变换（`bandscope/builtin/data/service.py:1821–1849`），显示快照不能直接等同未变换数据。

**一次性计算并非已证实的单步解。** 两边的 `run_oneshot_code` 目录可见，内置普通分析名单已经包含该名（`tools.py:803–807,868–871`），不能只凭开关判断授权。输入 schema 声明 `frames/reference/result_id/revision`，实际解析按页或源抓快照、筛范围、验维数，未见按这些字段选择临时结果或完整帧序列（`tools.py:368–382`、`runtime.py:2672–2749`）。选择 volume4d 不会使当前单帧自动变四维。另有隔离可用性检查，小数组至多 256 个元素附值，输出摘要或本机文件没有直接可提交的测量 ID（`one_shot.py:644–672,693–720,758–783`）。不把计算授权、隔离、四维输入或网络边界视作已获得。

### D-01　弱信号断段与追加变更

按题面仅推演，未创建、试用、安装或运行该插件。未给出实际可操作 A/B 页时应记录输入待建，不能把模型输出示例当验收。

| 阶段 | 内置制作 | 外部目录与会话 | 送达与验收条件 |
|---|---|---|---|
| 找入口与工程 | 制作模式查实时契约、选择或绑定作品，可搜索、分段读取 | 可见 `inspect_plugin_contracts/query_plugin_api`、`list_projects/find_project`、整文件读。分析标签下仍看得见写删、试用和自测。通用审批可能先阻断读取 | 先要求已有隔离制作范围与目标工程授权。对话模式字段不能作为工程许可。工程列表、路径和摘要不能证明收到了完整可编辑工程 |
| 首版写入 | 内置可全文件写、读回、检查、diff，已绑定作品可做基线局部编辑 | 首写 `plugin.json` 和空 baseline 可建合法新工程。旧整文件写在 `_check_project_boundary` 提前返回，仍受动作档位、冲突、工程存储校验。未见逐工程外部批准与制作模式等价约束，不把这一差异当用户授权 | 获准后按清单、算法、入口、说明、数值和 UI 自测逐文件取回，核工程 ID、文件摘要、工程摘要、实际可再编辑性。保留为本机制作工程即可，勿走安装和发布。见 `runtime.py:1499–1548,1833–1838,2620–2659`、`projects.py:184–209,602–651` |
| 取当前图与交互 | 两路可指导作者用公开槽位、活动视图与只读二维快照。每次查询重新取快照，校验形状和横轴，空输入先清旧结果，再提示 | 外部工具能写实现，不自带可操作 A/B 两个测试页面。参见 `plugins/integral_demo/entry.py:229–289,581`，仅借公开接入方式 | 本题按 (ny,nx) 逐列比较，任一值达到阈值即有信号。保持原顺序，连续弱列按含端点计数，明确区分零段与无输入。数值自测可传 A/B 和坐标；界面另查改阈值、切图、空白提示、原数组未变 |
| 自测和试用 | `check_project → test_project` 或 `test_plugin_interaction`，按报告和授权申请试用，内置有工程卡 | 两个测试入口复用同一自测服务，返回报告，不能算独立两份验证。加载另查摘要、自测或人工确认及试用宿主，拿到字段不表示批准 | `runtime.py:2494–2507`、`projects.py:716–765,776–848`、`bandscope/contracts/agent.py:182–203,209–260`。分别核静态、数值、交互断言和报告摘要。短于自测耗时的客户端超时不能当作自测未执行，普通烟测不证明按钮、列表和提示正确 |
| 变更最短段长 | 定位逻辑、控件、说明与断言，按全文件基线局部编辑后读回 | 缺搜索、分段读和局部编辑，只能取整文件、按最新基线全量写回。现有写工具说明仍推荐外部不可用的编辑链。客户端裁剪时不可凭不全的文本覆盖 | 最短默认 2、允许 1，重验 A 的单列与末端、恢复默认、阈值相等、B 和空白，重做说明、自测、摘要核对，已试用才按流程重载。旧报告与新摘要不符即作废。见 `tools.py:658–678`、`projects.py:250–274,780–795,865–879`、`test_agent_project_edit_and_retry.py:200–245` |

**实际送达的两个阻点。** 一是驱动 `load_synthetic_data("2d")` 给固定 8×10 数据，不能把它当 D 的 3×8。数值子进程可从声明传数组和参数，界面需另备可操作的隔离输入并断言实际显示（`bandscope/kernel/_selftest_child.py:65–104`、`bandscope/kernel/selftest_runner.py:510–530,569–640,969–1065`）。二是 `write_project_file.content` 声明 262,144 字符，内置模型参数解析另限 65,536 字符，MCP 入站按整行 UTF-8 字节计，达到 256 KiB 时读线程直接结束。超长 JSON、中文或转义可能先触发传输上限（`tools.py:320,667–673`、`recovery.py:11,44–48`、`mcp_bridge.py:11,163–179`）。建议返回可判定的长度错误、摘要及可行下一步，小文件也要检查返回内容是否完整。

## 建议排序与验收口径

1. **先收紧并说明外部权限，Agent 与宿主共同负责。** 分开桥接开关、客户端同意、源、工程、目录、发图、执行及安装权限，显示当前生效范围。先验默认档读、改档不扩权、取消及时失效、记录仅归属原会话，保留人工边界。先解决文档与运行差异，再扩展外部制作。
2. **统一写入和恢复，分发层与插件作者共同负责。** 保留通用发现，写动作说明推荐入口、作用目标、去重期限和查询办法。验证包装、直调、混用、超时、重连、热换。已有缓存和引用校验应复用，历史直调兼容范围需要裁决。
3. **改善同题最短路径，科研页型与 Agent 共同负责。** 让调用者发现维序、完整扫描坐标、页参数与可核验产物，先做只读摘要和显式取数对照。以 C 的逐帧表、非等距断线图及原页不变，D 的可取回工程、两版内容绑定断言和可见交互验收。记录有效工具次数、失败类型、送达字节和授权次数，避免由目录规模推导模型优劣。
4. **确定兼容目标后再扩协议。** 先明确支持哪些客户端构型、旧协议日期与现代版回退政策。按源码和冻结版分别验证首启、工作目录、权限、目录刷新、图像和错误是否送达、取消及恢复。未要求开放网络监听、多客户端同时写入或引入完整新框架。
