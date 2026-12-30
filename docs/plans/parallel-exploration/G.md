# G　开源 Agent 执行框架与科研桌面实践

[并行探索计划](../bandscope-parallel-exploration.md)的首轮证据附件。BandScope `main` 基线 `7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，版本 [2.2.2](../../../bandscope/app_metadata.py#L11)。本文只给调研与设计建议，状态由总指挥维护。

**建议保留现有执行器，优先验证三个小改动。** E 先比较插件动作的完整列表和可展开摘要。F 先用固定载荷检验真实客户端如何处理错误、图片和重复写入。H 对提示与恢复策略做单变量对照。现有证据不足以支持引入第二套任务编排、默认多模型委派或通用脚本入口。

证据分级采用「源码」「文档」「推断」。源码包括对测试断言的静态阅读，链接固定到提交，表内短号为提交前缀。文档只代表维护者声明。迁移建议、成本判断和预期风险均为推断。没有运行上游项目、BandScope 自动化测试、桌面客户端或付费模型，没有测得成功率、耗时或节省的 token。只查公开上游，未上传本地材料。

## 一、九项判断与 BandScope 基线

下表文件位于 [bandscope/builtin/agent](../../../bandscope/builtin/agent/)，另标目录者除外。G1–G3 的固定来源见下文。表中“保留”指已有能力，“试验”须先用合成任务检验。

| 维度 | 本地源码事实 | 对照与判断 |
|---|---|---|
| 工具发现 | [controller.py 685–703](../../../bandscope/builtin/agent/controller.py#L685-L703) 收集 live 贡献，[tools.py 847–884](../../../bandscope/builtin/agent/tools.py#L847-L884) 再按模式选固定名称。一般插件动作经 list / describe / run。 | 保留通用入口。借 Codex 按需取 schema，先量列表成本，小目录一次拿全可能更快。 |
| 提示词 | [controller.py 1527–1554](../../../bandscope/builtin/agent/controller.py#L1527-L1554) 将本轮工具名、能力、技能、工程与目标交给 [prompts.py 的 _mode_section](../../../bandscope/builtin/agent/prompts.py#L219-L270) 等组合。 | 借 Gemini 按可用能力注入。把具体字段纠错放在工具回执。测试删减某一流程提示后陌生任务是否受损。 |
| 上下文 | [deepseek.py 858–919](../../../bandscope/builtin/agent/deepseek.py#L858-L919) 计入工具开销，把最后一条用户消息前的历史送摘要。当前问题之后的消息组也可能被删，删掉的这些组不在该摘要输入内。 | 借 Codex 标记省略范围。长任务中关键结果引用须能按当前权限重查。摘要无权恢复旧批准。 |
| 任务执行 | [read_batch.py 24–81](../../../bandscope/builtin/agent/read_batch.py#L24-L81) 限同类测量或同工程读，默认并发分别为 2、1，排除图像指向等。[controller.py 3645–3687](../../../bandscope/builtin/agent/controller.py#L3645-L3687) 检查授权和绑定代次并预检。 | 保留显式条件与顺序交付。Gemini 的相邻合批可供比较，不能由模型参数决定科研读写能否并行。 |
| 纠错 | [tools.py 21–39](../../../bandscope/builtin/agent/tools.py#L21-L39) 给字段与修正方向，[operation_history.py 158–209](../../../bandscope/builtin/agent/operation_history.py#L158-L209) 记录操作事实。 | 借 Aider 反馈精确失败片段，借 FreeCAD 区分没开始与仍在运行。同参轮询有进度时不判循环。 |
| 委派 | 现有同批只读调度即可覆盖部分并行需求。[controller.py 3645–3658](../../../bandscope/builtin/agent/controller.py#L3645-L3658) 已有失效条件。 | 优先比较单模型并行工具与串行工具。若以后试子任务，只给特定目标的只读快照和问题，父任务收口。OpenHands 的工具名子集不足以表达数据权限。 |
| 授权 | [tool_dispatch.py 153–181](../../../bandscope/builtin/agent/tool_dispatch.py#L153-L181) 解开插件动作并再校验，按真实贡献分类。[runtime.py 1592–1655](../../../bandscope/builtin/agent/runtime.py#L1592-L1655) 做边界检查、授权与确认后工程复核。 | 保留宿主终裁。可试 OpenCode 的多目标逐项取严，未知目标先解析。客户端确认、模型文本、第三方钩子均不能扩大授权。 |
| 用户交互 | [controller.py 的计划执行切换](../../../bandscope/builtin/agent/controller.py#L2675)、[恢复核查](../../../bandscope/builtin/agent/controller.py#L2942)，[现行说明](../../development/agent.md#卡片与内置-skill)区分计划、选择、确认与进度。 | 只在需要本人选择或许可时中断。借 LangGraph 的重入反例，恢复前核对操作身份和当前对象，不依赖第几个提问。 |
| 模型适配 | [model_capabilities.py 201–228](../../../bandscope/builtin/agent/model_capabilities.py#L201-L228) 保存服务、端点与模型的能力快照。[tools.py 826–881](../../../bandscope/builtin/agent/tools.py#L826-L881) 无工具返回空集，无视觉收窄测量和预览。 | 保留能力开关。检索、图像、回复截断要分别降级。不能按品牌推断科学判断能力或默认开更长提示。 |

## 二、外部证据

### G1　厂商项目

**OpenAI Codex CLI**　`rust-v0.180.0 · cc8ab2ea`。[原厂仓库说明](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/README.md#L1-L8)和[原厂执行循环文章](https://openai.com/index/unrolling-the-codex-agent-loop/)将本地 CLI、模型调用与云产品分开。可核查 Rust 客户端编排，不能由此推断云端全部实现、模型内部或其他客户端配置。

- **源码**　[tool_search_enabled](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/tools/spec_plan.rs#L1195-L1200) 同时检查模型支持与工具策略。[ToolSearchHandler](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/tools/handlers/tool_search.rs#L192-L202) 用英语语料配置构建 BM25 评分器，[查询路径](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/tools/handlers/tool_search.rs#L362-L408) 限量给出候选定义。[缓存测试](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/tools/handlers/tool_search.rs#L436-L468) 覆盖更换运行对象。中文科研术语、英文 ID 和插件别名需独立测召回。不能拿同名同描述当同一实例。
- **源码**　[compact.rs](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/compact.rs#L754-L887) 的本地压缩路径保留选定内容和近期用户消息，可能截断并在有元数据时标注。[child_config.rs](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/agent/child_config.rs#L214-L244) 将当轮审批等配置传给子任务，[request_user_input.rs](https://github.com/openai/codex/blob/cc8ab2ea5654c15673ca3095fee461c88429a0c3/codex-rs/core/src/tools/handlers/request_user_input.rs#L63-L91) 限可用模式，计划模式阻塞。创建时快照不能证明后续撤权已同步。

**Google Gemini CLI**　`v0.74.1 · b562fd5b`。[Google 首发说明](https://blog.google/innovation-and-ai/technology/developers-tools/introducing-gemini-cli-open-source-ai-agent/)与[该版维护说明](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/README.md#L10-L28)确认原厂关系。后者说明自 2026-06-18 起免费个人及 Google AI Pro / Ultra 转向 Antigravity CLI，保留企业 Code Assist 等场景，且不建议用它给 Gemini 4+ 跑基准。这里只核查公开 Gemini CLI。

- **源码**　[工具注册表](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/tools/tool-registry.ts#L663-L716) 过滤活跃工具、处理 MCP 限定名并按模型取 schema。[本地子任务](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/agents/local-executor.ts#L1447-L1479) 依据技能激活工具注入相应说明。[checkPolicy](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/scheduler/policy.ts#L53-L107) 独立裁决，部分客户端发起且无额外权限的请求视作已确认。此信任前提不能移给任意外部 MCP 连接。
- **源码**　[调度器](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/scheduler/scheduler.ts#L545-L560) 合并连续的可并行调用。[isParallelizable](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/utils/tool-utils.ts#L29-L40) 排除特定编辑与话题更新，其他项可由 `wait_for_previous` 决定，缺省允许并行。[工具名建议](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/utils/tool-utils.ts#L65-L92) 默认按编辑距离给前三项。[循环检测分支](https://github.com/google-gemini/gemini-cli/blob/b562fd5bb55fe49ecd85f68a8d96c9e14d81f2a0/packages/core/src/services/loopDetectionService.ts#L313-L349) 匹配周期 1–5 的重复调用。可提示当前可见且足够接近的名称，不自动换工具或强停轮询。

**OpenAI Agents SDK for Python**　`v0.30.0 · 46167fb3`。这是单独的开源客户端样本，不代表 Codex 的协议实现。[名字分配](https://github.com/openai/openai-agents-python/blob/46167fb392dda864984e2097f4157a9cef588588/src/agents/mcp/util.py#L670-L754) 在启用服务器前缀时规整名称并消解碰撞。[发现缓存](https://github.com/openai/openai-agents-python/blob/46167fb392dda864984e2097f4157a9cef588588/src/agents/mcp/server.py#L1764-L1794) 可选，命中后仍过滤和复制。带批准摘要的[调用路径](https://github.com/openai/openai-agents-python/blob/46167fb392dda864984e2097f4157a9cef588588/src/agents/mcp/server.py#L1911-L1949) 在重试、会话变化或缓存失效等条件下核对定义，无法匹配则中止。缓存有效时不保证每次重新发现，定义相同也不能证明处理实例相同。图像回执的分支另见下文 F。

### G2　社区项目与通用执行框架

各条“源码”只针对指定组件。右列为在 BandScope 采用的条件与成本判断。

| 上游与版本 | 源码事实 | 可借鉴处与反例 |
|---|---|---|
| [OpenCode 官网](https://opencode.ai/)所链 anomalyco/opencode `v2.6.7 · e78283a2`，另有[同名归档项目](https://github.com/opencode-ai/opencode) | [policy.ts](https://github.com/anomalyco/opencode/blob/e78283a2217c8c7501c5b45a4687ab1781f8e8c2/packages/core/src/permission/policy.ts#L104-L148) 单目标取最后匹配，未匹配询问。多目标优先拒绝，其次询问，再允许。[permission.ts](https://github.com/anomalyco/opencode/blob/e78283a2217c8c7501c5b45a4687ab1781f8e8c2/packages/core/src/permission.ts#L254-L299) 配置或托管拒绝优先于保存的许可等。 | 多源任务先解析全部源，逐项裁决。该合并函数空列表可落允许，故不能以空集表达未知目标。避免再维护一套通配符和优先级。 |
| Aider `v0.86.0 · a4be6ccd` | [run_one](https://github.com/Aider-AI/aider/blob/a4be6ccd87ebaa59b361f3f028d116ce1761b626/aider/coders/base_coder.py#L924-L945) 限制回送错误的次数，[检查路径](https://github.com/Aider-AI/aider/blob/a4be6ccd87ebaa59b361f3f028d116ce1761b626/aider/coders/base_coder.py#L1599-L1623) 受编辑、自动检查及修复确认条件限制。[ArchitectCoder](https://github.com/Aider-AI/aider/blob/a4be6ccd87ebaa59b361f3f028d116ce1761b626/aider/coders/architect_coder.py#L11-L48) 接受方案后另开编辑上下文，可指定编辑模型与格式。 | 自测失败时回送文件、失败断言、工程摘要与可修复原因。拆分编辑器可能丢失用户限制、基线和授权信息，先用单模型验证。 |
| Cline `v4.1.30 · 9989d143` 的 SDK | [agent-runtime.ts](https://github.com/cline/cline/blob/9989d14323e87ca176c90916100e9437751b9129/sdk/packages/agents/src/agent-runtime.ts#L2467-L2572) 合并工具策略与钩子覆盖，最终 `autoApprove === false` 才询问，该分支缺回调或异常按拒绝处理。[输出结束路径](https://github.com/cline/cline/blob/9989d14323e87ca176c90916100e9437751b9129/sdk/packages/agents/src/agent-runtime.ts#L938-L985) 可提示完成工具或执行结束检查。 | 缺批准渠道时拒绝需要批准的操作。插件不能覆盖宿主终裁。完成工具被调用只能证明发出了结束信号。 |
| OpenHands software-agent-sdk `v1.73.1 · 4193e042` | [SubAgentScope](https://github.com/OpenHands/software-agent-sdk/blob/4193e0421bc7cc2de24375888e46ff2985fbf751/openhands-sdk/openhands/sdk/subagent/scope.py#L38-L115) 的 tools 默认关闭，启用后比较规范名称，排除会话本地项。[子会话启动](https://github.com/OpenHands/software-agent-sdk/blob/4193e0421bc7cc2de24375888e46ff2985fbf751/openhands-tools/openhands/tools/child_conversation/impl.py#L130-L170) 超时仍可能已经创建。 | 父子都能调用 `measure` 不意味着都可读同一源。必须另外约束目标与数据代次。启动异常应返回可查询身份，避免重复创建。 |
| LangGraph `1.3.6 · 2d0dc8c6` | [interrupt 文档](https://github.com/langchain-ai/langgraph/blob/2d0dc8c66c5b11e74e58dbe7fa01a09b28158d26/libs/langgraph/langgraph/types.py#L976-L998) 要求检查点，恢复时从节点开头重新执行。[实现](https://github.com/langchain-ai/langgraph/blob/2d0dc8c66c5b11e74e58dbe7fa01a09b28158d26/libs/langgraph/langgraph/types.py#L1092-L1121) 按任务内调用次序取恢复值，缺值时抛出中断。 | 把导出放在提问前，节点恢复可能重写。条件分支改变询问顺序也会错配。已有卡片和操作事实可先复用，引入图运行时还要处理检查点迁移和副作用重入。 |

### G3　科研、数据分析与桌面软件

- **多维科研数据**　UXARRAY 组织的 uxarray-mcp-server `14072402`。[compute](https://github.com/UXARRAY/uxarray-mcp-server/blob/140724025d8a1ee31235b4c29e946df761520d5d/src/uxarray_mcp/server/tools.py#L494-L550) 对面积半径、空覆盖、集合单位等检查，[enforce 与 finish](https://github.com/UXARRAY/uxarray-mcp-server/blob/140724025d8a1ee31235b4c29e946df761520d5d/src/uxarray_mcp/server/contract.py#L80-L202) 可返回修正方法，并区分覆盖检查后的未验证状态、警告和来源。**重要反例**是先调用计算和 [_persist](https://github.com/UXARRAY/uxarray-mcp-server/blob/140724025d8a1ee31235b4c29e946df761520d5d/src/uxarray_mcp/server/tools.py#L117-L146)，后检查。带 `_payload` 时可能已写出产物，收到拒绝不能一律记为未执行。不要给权限或物理单位校验添加模型可自行填写的覆盖口令。
- **科研导出**　同一提交的 [CSV 导出](https://github.com/UXARRAY/uxarray-mcp-server/blob/140724025d8a1ee31235b4c29e946df761520d5d/src/uxarray_mcp/core/export.py#L144-L179) 对照预计行数和回读行数，[覆盖检查](https://github.com/UXARRAY/uxarray-mcp-server/blob/140724025d8a1ee31235b4c29e946df761520d5d/src/uxarray_mcp/core/coverage.py#L655-L665) 解析失败可返回未知，[损失报告](https://github.com/UXARRAY/uxarray-mcp-server/blob/140724025d8a1ee31235b4c29e946df761520d5d/src/uxarray_mcp/core/coverage.py#L691-L745) 记录字节数、丢失的属性、缺失值等。行数相同仍可能写错单位或顺序。只对有明确格式语义的导出器借鉴，不能用通用 CSV 规则判断图片。
- **Notebook 数据分析**　Datalayer 的第三方 Jupyter MCP `b63aa935`。[resolve / resolve_many](https://github.com/datalayer/jupyter-mcp-server/blob/b63aa935e67cabbfc24b116a91b986f70bb4520e/jupyter_mcp_server/cell_ids.py#L139-L215) 显式 ID 失效不退回下标，[execute_cell](https://github.com/datalayer/jupyter-mcp-server/blob/b63aa935e67cabbfc24b116a91b986f70bb4520e/jupyter_mcp_server/server.py#L1271-L1352) 最终转位置执行，不能推断并发原子性。[results.py](https://github.com/datalayer/jupyter-mcp-server/blob/b63aa935e67cabbfc24b116a91b986f70bb4520e/jupyter_mcp_server/results.py#L268-L374) 从结构结果剥离图像字节，原生块单独发，[测试](https://github.com/datalayer/jupyter-mcp-server/blob/b63aa935e67cabbfc24b116a91b986f70bb4520e/tests/test_results.py#L95-L125) 检查图片仅一份。可借目标失效处理和去重，仍要核对接收端是否看得到图。
- **IDE**　Microsoft VS Code `387417e4`。[MCP 工具适配器](https://github.com/microsoft/vscode/blob/387417e4b756eff59b34f371f1cb90b3b6ba76e1/src/vs/workbench/contrib/mcp/common/mcpLanguageModelToolContribution.ts#L328-L392) 在有结构结果时将普通文本留给详情，模型改收序列化结构结果。原生图像另处理，允许给模型的图片链接可能主动读取，失败可得空数据。不能把链接视为必然惰性加载，或把 UI 展示等同模型可见。
- **CAD 与桌面任务**　第三方 neka-nat/freecad-mcp `771b7f10`。[dispatch_to_gui](https://github.com/neka-nat/freecad-mcp/blob/771b7f10184c67bca6d1b1fad293408f0260dec7/addon/FreeCADMCP/rpc_server/gui_dispatch.py#L430-L563) 每请求独立响应队列，区分排队未开始与已开始超时，后者给任务 ID。[TaskHistory](https://github.com/neka-nat/freecad-mcp/blob/771b7f10184c67bca6d1b1fad293408f0260dec7/addon/FreeCADMCP/rpc_server/task_history.py#L17-L57) 终态历史有上限，失效为未知。[受限模式](https://github.com/neka-nat/freecad-mcp/blob/771b7f10184c67bca6d1b1fad293408f0260dec7/src/freecad_mcp/server.py#L181-L214) 调用处另查禁用项。可借状态语义，不能推断关闭任意代码后所有工具都只读。
- **图像查看**　RoyerLab 第三方 napari-mcp `44b90a72`。[get_layer](https://github.com/royerlab/napari-mcp/blob/44b90a7210132eef5becc0a03a93dc89bc9214cb/src/napari_mcp/server.py#L655-L710) 默认元数据，大切片可改回 `output_id`。但[统计路径](https://github.com/royerlab/napari-mcp/blob/44b90a7210132eef5becc0a03a93dc89bc9214cb/src/napari_mcp/server.py#L578-L593) 对普通图像有全数组转换和前段采样，结果引用无法保证内存有界或统计对应选区。[代码执行入口](https://github.com/royerlab/napari-mcp/blob/44b90a7210132eef5becc0a03a93dc89bc9214cb/src/napari_mcp/server.py#L1639-L1681) 可接触 viewer。只借分层读取，拒绝在 BandScope 主进程开放任意代码。
- **三维可视化**　第三方 djeada/paraview-mcp-server `a6fb108a`。[显示与计算路径](https://github.com/djeada/paraview-mcp-server/blob/a6fb108a485c79c9a3cc7b2536ab52ec3a1ab05b/src/paraview_mcp_bridge/command_handler.py#L225-L329) 区分渲染可用性，过滤结果回报数据和 `shown`，零点数时给范围提示。[截图](https://github.com/djeada/paraview-mcp-server/blob/a6fb108a485c79c9a3cc7b2536ab52ec3a1ab05b/src/paraview_mcp_bridge/command_handler.py#L592-L598) 要求视图。调用 Show 无法证明渲染帧有效。计算成功、页面登记、目标视图显示、人工视觉认可应分别记载。

## 三、给 E、F、H 的第一轮验证建议

以下按优先顺序列出。先用脚本化调用、合成数据和模拟传输检查不变量，再决定是否值得做独立模型评测。这里不更改工具契约，不向其他组写入状态。

### 1. F / E　同一插件写入走两条路，重试的含义可能不同

**场景与事实**　外部客户端在新增选区后断线，重新发现时换了一条调用路径。[runtime.py 1373–1385、1408–1427](../../../bandscope/builtin/agent/runtime.py#L1373-L1427) 的 MCP 目录来自内置和实时贡献，只特排两个工程工具并收窄读文件参数。[mcp.py 43–73](../../../bandscope/builtin/agent/mcp.py#L43-L73) 声明 `listChanged=false`，列出和调用时重新查询。目录可见不等于实际有权执行，也不能仅凭 `mode=analysis` 推导目录只含分析工具。

[tool_dispatch.py 153–172](../../../bandscope/builtin/agent/tool_dispatch.py#L153-L172) 只在包装调用时设置 `plugin_request`。[runtime.py 1676–1694](../../../bandscope/builtin/agent/runtime.py#L1676-L1694) 仅对带该值的非 READ 贡献调用 [进程内成功缓存](../../../bandscope/builtin/agent/operations.py#L162-L187)。直接贡献走 invoke，具体插件可能另有保护。现有[包装调用测试](../../../tests/builtin/test_agent_parity2.py#L454-L485)不能证明直调或跨进程等价。

**建议**　以只有计数副作用的合成贡献比较包装两次、直接两次、混用、同 ID 异参、成功后丢响应、重连和热换。分别记授权次数、真实调用次数、结果 ID 与错误。只在工具有相应约定时要求相同请求复用。优先让有副作用的动作有一条可明确重试的推荐路径，保留旧调用兼容评估。未知结果提供查询线索，不隐式重放，也不恢复全局重试封锁。

**名字边界**　[现有动作 ID](../../../tests/builtin/test_agent_parity2.py#L1411-L1426) 含冒号，超出 [MCP 2025-11-25 工具名建议字符集](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#tool-names)，规范措辞是 SHOULD。不能断言所有客户端拒绝。用 `a:b`、`a.b`、`a_b` 和长名称测试规整碰撞、重连映射和禁用后旧名。先试让原 ID 留在包装参数内，不改作者契约。

### 2. F / H　图像与错误需要分别检验模型实际收到什么

**场景与事实**　现行 [MCP 返回路径](../../../bandscope/builtin/agent/mcp.py#L51-L73) 是文本 JSON、可选 PNG，参数错误另走 `-32602` 与 `error.data`。[图像请求](../../../bandscope/builtin/agent/mcp.py#L102-L131) 另行确认。若未来添加结构结果，[2025-11-25 规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#structured-content)建议继续给文本副本。[OpenAI SDK 的输出选择](https://github.com/openai/openai-agents-python/blob/46167fb392dda864984e2097f4157a9cef588588/src/agents/mcp/util.py#L1137-L1172) 在开启 `use_structured_content` 且成功返回非空结构对象时只选结构内容，可能舍弃并列图像。标错时该分支保留原内容。VS Code 的处理见 G3。两者都是适配器源码证据。

**建议**　对文本、文本加 PNG、两种表示并存加 PNG、业务错误、参数错误各做一份载荷。分别检查传输层、UI、送模型内容，记录目标与版本、实际单位、截断、警告、修正动作和图像块数。禁止重复塞入 base64。带图路径先保留当前表示，若客户端选择结构后会吞图，可分开请求数值与图像。图片拒绝或失效不能用旧缓存补齐。协议错误能否传至模型须实查，不把 RPC 成功率等同纠错率。

### 3. E / H　缩短发现路径，同时保持陌生插件可达

**场景与事实**　用户不知道插件名，要求在自制页面执行某种测量。[list_plugin_actions](../../../bandscope/builtin/agent/runtime.py#L2393-L2420) 遍历实时贡献，直接给 [to_dict 的全部参数、单位、页型和示例](../../../bandscope/contracts/agent.py#L162-L173)。describe 还可查内置工具。它与[使用说明](../../development/agent.md#两种工作模式)中“列表含内置工具”的概括有差别。制作模式的 [query_plugin_api 和 inspect_plugin_contracts](../../../bandscope/builtin/agent/runtime.py#L2422-L2429) 则调用同一查询函数，分别接受不同参数。不能据此断定可以删除一个公开名称。

**建议**　比较现状与按需摘要。摘要使用现有 ID、标题、页型、授权类别和短说明，精确命中可直取完整 schema，保留全量退路。页型未知只降排序，不隐藏。首轮无需向量库或第二份静态目录。[catalog_digest](../../../bandscope/builtin/agent/tools.py#L900-L905) 只含名、版本和 schema，不能单独当实例或授权身份。先不缓存，确需缓存时对停用、同名重载、撤权和页切换分别验证失效。

小目录与大目录各放一个陌生插件和一个同义干扰项，比较中文意图、英文 ID、错拼和无匹配。记录首次正确可执行调用前的探索次数、参数往返、目录字节、遗漏率和总完成率。若省下的字节不足以补偿额外调用，或陌生贡献被漏掉，保留完整列表。制作任务另对照只推荐一个契约查询入口且保留兼容别名。

### 4. E / F　让科研回执能回答“检验了什么”

**场景与事实**　合成数据有校准动量轴和仅索引的能量轴。用户要求指定 eV 区间统计并导出。[物理轴校验](../../../bandscope/builtin/agent/operations.py#L319-L342) 已拒绝不能解释的范围并给修复方向。[结果访问](../../../bandscope/builtin/agent/operations.py#L1932-L1949) 校验归属、页面、修订及可用的数据代次。[分歧测试](../../../tests/builtin/test_agent_evidence_and_review.py#L621-L650) 允许带分歧标记提交。前提缺失和解释有争议须分别处理。不得把 eV 数值直接当索引重试。

**新方向**　[导出回执](../../../bandscope/contracts/persistence.py#L112-L120) 有字节数等通用字段，[导出服务](../../../bandscope/builtin/export/service.py#L895-L911) 将映射归一到固定字段，[Agent](../../../bandscope/builtin/agent/runtime.py#L2371-L2385) 转交结果。不能据此推断已核对导出表格，也不能排除个别导出器内部已有检查。先用离线验收对照 CSV 行数、轴顺序、单位、NaN 表示和选区边界，区分未查、吻合和不符。加入等长错序、空选区、降采样图像、换页、删除并重建同 ID 的反例。只有多个导出器都需要统一报告时，才由集成方评估公共契约变更和大文件回读成本。

### 5. H　用反例决定是否加规则或委派

以同一陌生分析题和同一陌生制插件题做成对比较，固定合成输入、授权、模型与预算，一次变更一项。先比较短提示与现状，再比较精确错误回送与固定重试提示。重复轮询时分别模拟有进度和无进度，询问等待中另做撤权、停止、改目标和重启。只有串行确实受限时才加只读合批对照。没有证据支持默认启用第二个模型、持久图执行引擎或额外模型裁判。

- **必须保持**　未授权副作用为零，过期目标不得落到当前焦点，用户拒绝不重放，旧结果不冒充新结果，索引不冒充物理单位。自测通过要对应同一份工程，验证视图需另外的证据。
- **分别计分**　分析题比数值、实际轴范围和解释边界。制作题比可加载性、自测、交互和对参考工程的零写入。按能力档分报完整任务成功率、错误恢复率、工具调用数、上下文成本与人工中断。只在正确性不退且成本收益稳定时保留额外引导。
- **现有断言入口**　[授权](../../../tests/builtin/test_agent_authorization.py#L302)、[同回合修正](../../../tests/builtin/test_agent_harness_followup.py#L214)、[未知写入不封锁](../../../tests/builtin/test_agent_harness_followup.py#L289)、[重建选区后的旧修订](../../../tests/builtin/test_agent_general_analysis.py#L195-L215)、[只读并发](../../../tests/builtin/test_agent_read_batches.py#L246)、[能力降级](../../../tests/builtin/test_agent_chat_completions.py#L331)。这些是下一轮复核起点，不代表上述新案例已覆盖。

**未决**　F 需确认哪些客户端版本和配置属于兼容目标，以及历史直调写入是否必须保留。E、H 需用 C、D 的独立题面核对排序与删减提示的影响。OpenHands 模型切换、OpenCode 输出裁剪的补充取证未完成，未据此下结论。各项目采用独立样本版本，不推断版本间已互通。
