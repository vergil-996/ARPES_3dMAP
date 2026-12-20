# BandScope Agent 通用交互与任务恢复优化计划

**已完成 Stages 0–5 离线实施与 Stage 6 自动化回归，已随 v2.0.3 发布（2026-12-20）；真实模型盲测与桌面窗口人工验收待执行。** 本文是该项优化的实施状态主记录。已核对代码、在隔离环境完成实现与回归。真实模型盲测和真实桌面窗口验收尚未执行，不记为已通过。

让 BandScope Agent 在各类任务中识别需要用户决定的事项，遇到中断时说清原因和下一步。用户从对话和浮标就能判断任务进度、是否需要操作，以及哪些结果已经验证。

## 已确定的通用行为

- **跨任务通用能力。** 分析、插件制作等工作流共用判断原则。禁止针对特定任务、数据集、工程名或提示词写定向规则。既往案例仅作问题证据。
- **普通模式默认积极澄清。** Agent 主动了解用户意图、使用场景和重要偏好，必要时根据回答继续追问。用户无需启用计划模式或特意要求提问。
- **Harness 强制检查需求。** 首次执行影响结果的关键操作前，模型必须核对目标、约束、重要选择及其依据。Agent 执行层（Harness）检查这些信息是否齐备，拦住依赖未决事项的操作。信息齐全就执行，无需额外审批。
- **自适应提问。** 每轮问 1–3 个问题。相互独立的问题可以一起问。若前一个答案会改变后续选项，先听完回答，再调整或省去后续问题。
- **澄清后直接执行。** 普通模式下，关键需求明确后就按用户的回答执行，省去额外的方案复述和审批。需要用户授权的操作仍须按原有规则确认。计划模式保留计划审批。
- **持续自主推进。** 模型结束回复时，如果任务仍有明确的未完成项且能取得实质进展，Agent 继续处理剩余事项。连续没有进展、权限不足或需要用户决定时暂停，说明已完成的部分、受阻原因和下一步。保留用户叫停和必要的人工确认。
- **模型主动说明，Harness 兜底。** 当需要用户回答、授权、确认操作或处理异常时，模型在对话中简要说明原因和下一步。缺少说明时，Harness 根据真实状态补充提示。操作卡提供相应选项。
- **橙灯表示正在自主恢复。** Agent 正在核查或纠正错误时显示橙色。恢复成功且仍在工作时转蓝，异常导致无法继续时转红。
- **单击浮标定位到最需要处理的消息。** 多个会话同时等待处理时，先定位异常中断，其次是等待确认，最后是等待回答。打开对应会话并定位到相关消息或操作卡。

## 实施范围与顺序

**运行中切换会话。** 建议恢复左栏的会话切换、搜索与新建入口，保留每个会话各自的草稿、任务、未读和待处理卡片。切换只改变当前查看的内容。原任务继续推进，相关授权与模式限制仍然有效。

先恢复运行中的会话切换，再让需求检查、任务恢复和浮标共用同一份任务记录。阶段 1 可独立交付。阶段 2 建立状态记录，阶段 3 和 4 分别处理执行前检查与结束判断，阶段 5 统一反馈，阶段 6 做集成验收。

以下是实施建议。源文件名相对 [`bandscope/builtin/agent/`](../../bandscope/builtin/agent/)，测试文件名相对 [`tests/builtin/`](../../tests/builtin/)。阶段 0 和 1 的现场记录描述现有问题，后续验收均针对修改后的版本。

相关约定见[模块地图](../architecture/repository-map.md)、[开发与测试](../development/testing.md)、[Agent 与 MCP 使用说明](../development/agent.md)和[双模式计划第 5.1 节](agent-dual-mode.md)。

## 阶段 0　固定现状和兼容边界

**开工前。** 从仓库根目录执行 `git status --short`，阅读适用的 `AGENTS.md`。核对[协调层拆分与只读批处理计划](agent-coordination-and-readonly-batches.md)与工作区差异。排查时已有协调层拆分、工具分发与只读批处理等未提交文件，保留已有改动，在实际源码上增量修改。

**建立对照。** 先跑文末的 Agent 定向测试和工具目录审计，记录已有失败。为后续每项修改先补一个能触发旧问题的隔离用例。自动化只用合成数据、临时目录和离线模型替身。凭据、真实用户会话与实验数据不进回归样本。

**现有故障。** 已观察到三条不同路径最终都显示空闲或未读。模型只说下一步就正常结束，操作卡等待点击却结束回合，工具因目标不匹配而拒绝执行却被显示为用户取消。分别保留这三类事件序列，替换其中的任务内容和名称。

**通过条件。** 有可对照的历史记录、任务状态、工具回执和浮标输出。后续测试能区分模型回复结束、业务完成、等待和受阻。

## 阶段 1　运行中仍可切换会话

**复现依据。** [`dialog.py`](../../bandscope/builtin/agent/dialog.py#L1837) 的 `_task_active()` 将运行、后台计算和等待回答等都视为活动状态。`_sync_controls()` 第 1837–1838 行对会话列表、新建和搜索统一调用 `setEnabled(not active)`。[`test_agent_window_phase5.py`](../../tests/builtin/test_agent_window_phase5.py#L1505) 的 `test_stream_batch_and_session_boundary` 第 1510–1512 行还要求这三个控件禁用。

**对照实验。** 在隔离的 Qt 离屏窗口里让 A 持续运行，单击左栏 B 后仍停在 A。通过齿轮右键菜单的「并行会话」选择 B，A 能在后台结束，结果只写入 A，B 的草稿保留。让 A 等待提问卡答复时，也复现了左栏被锁。通过菜单切到 B 完成另一项任务，切回 A 后原卡片仍能回答。

**改动。** 在 `dialog.py` 中把会话导航和当前任务的操作限制分开。保留齿轮菜单，左栏列表、搜索与新建常用入口可用。继续限制运行中修改当前任务的工作模式，删除会话仍需确认。切换只改变所查看的会话，不停止原任务、不替它授权、不改它的工程和数据绑定。

**切换路径。** 左栏和浮标复用 `_activate_session()` 与 `_bind_controller()`，保存旧草稿、解绑旧监听、清空旧显示队列，再恢复目标会话的草稿、流式文本和待办卡。`runtime.py` 继续按会话推进 `tick_controllers()`。所有迟到事件按会话和任务标识归属。后台更新只改变对应行与未读提醒，不抢走焦点。

**验收。** 将旧用例中的三项禁用预期改为可用，保留原有流式合并、菜单和消息隔离断言。用 `QTest.mouseClick` 点击真实列表行，不以直接调用切换函数代替。覆盖运行、后台计算、提问、授权、恢复、双会话并行、快速切回及搜索过滤。验证 A 与 B 各自的结果、未读、输入、卡片、停止按钮和模式锁。再跑 `test_agent_parity2.py` 与 `test_agent_read_batches.py`。

**性能复核。** `list_sessions_summary()` 会读取落盘会话并按更新时间排序。若解除禁用后仍有迟滞，用大量合成历史测量点击到目标内容显示的时间，并追踪列表重建与弹跳。仅在证实瓶颈后优化刷新范围。

## 阶段 2　统一任务记录和状态来源

**状态归属。** [`task_state.py`](../../bandscope/builtin/agent/task_state.py) 中的 `TaskRecord` 保存任务目标、范围版本、约束、用户决定、待决事项、交付项、证据、错误与无进展计数。将模型假设与用户明确决定分开，`prompts.py` 不得把默认值当作用户答复。`controller.py` 负责转换状态，`runtime.py` 只汇总，`dialog.py` 和 `pet.py` 按汇总展示。

**收尾规则。** 统一 `_finish_reply()`、`_close_turn()`、`_set_state()` 与异常路径的完成判断。模型请求可结束，任务可以仍待处理。待回答、待批准和等待后台结果都不得写成完成。区分用户终止、可恢复暂停、异常受阻和已验证完成。正在纠错作为任务活动阶段，避免浮标自行猜测。

**兼容性。** `sessions.py`、`export.py` 同步处理字段白名单、旧记录默认值、诊断脱敏和重开。保存必要的状态与证据引用，保留失败参数清理规则。恢复时重新校验授权、目标、版本及既有结果。切换模型服务后沿用现有交接限制，旧卡片和旧许可不得自动生效。

**验收。** 在 `test_agent_sessions.py`、`test_agent_coordination.py` 和 `test_agent_chat_completions.py` 验证上述状态的保存与重开、停止后的迟到消息、跨服务切回、历史兼容和脱敏。驱动同一序列时任务、窗口和会话摘要不得相互矛盾。

## 阶段 3　强制核对需求，按回答执行

**识别遗漏的关键选择。** 现有 `ask_user` 卡片支持每次 1–3 题，控制器能将回答写入任务记录。普通模式提示词把澄清条件限于结论或范围，容易漏掉影响使用体验的偏好。建议统一澄清条件，已知事实优先从已获授权的只读信息中核实。

**接入位置。** 阶段 2 完成后，在 [`controller.py`](../../bandscope/builtin/agent/controller.py) 接收整批调用之后、进入 `_try_start_read_batch()` 或 `_continue_batch()` 之前核对。建议新增无 Qt 依赖的 `requirements.py`，输入为任务范围、用户给定的条件、已核实事实和候选操作，输出为允许探索、补齐检查、等待用户或允许执行。

**需求记录。** `prompts.py` 与 `tools.py` 统一说明目标、作用对象、约束、完成依据、重要选择和依据来源。先允许已获授权的必要只读调查。首次影响结果、处理范围或使用方式的操作前，以及相关目标变更后，要求模型提交当前范围的检查记录。对会决定分析结论的操作也要核对，不能只看是否写文件。

**兼容现有工具。** 建议使用内置聊天专用的结构化检查，允许与已明确的操作同批返回。缺记录时先请模型补齐，不强迫用户重复说明。校验任务和范围标识、依据与实际待决项，不能只信模型自报已检查。内部检查不注册到公开工具目录、外部 MCP 或授权矩阵。计划模式继续先审批，目标模式继续验真，仅问答和无工具模型沿用原能力边界。

**分派与历史。** 在 `tools.py` 的聊天工具组合和控制器内处理检查记录，避免直接加入公共 `TOOLS`。在 `sessions.py` 中标记内部检查为不可重放，保留本轮工具配对。复核 `tool_dispatch.py`、`read_batch.py` 和 `mcp.py`，确保串行、后台与只读批处理都遵守检查结果，没有借道发布的私有工具。

**自适应提问。** 用 `ask_user` 和 `card_flow.py` 每次提出 1–3 个独立问题。先问会改变后续选项的事项，说明影响和有依据的推荐，允许自由回答。用户已明确或授权自行决定的事项在适用范围内复用。回答足够后直接执行，必要的授权确认仍然保留。

**防止沿用旧参数。** 若提问与依赖回答的操作同批出现，无论顺序都先拦截依赖动作。按原调用顺序为每个 `call_id` 配齐一条回执，未执行项标明 `executed=false`。回答或改口后，更新范围版本，重新生成受影响的动作。保留仍然有效的证据。旧检查不能在历史重放时再次批准执行。

**检查的边界。** 执行层能确保检查发生，无法保证模型识别全部语义歧义。判断哪些操作会影响交付时，既要考虑是否改变数据，也要考虑是否会决定分析结论、处理范围或交互方式。通过不同领域的新任务检验漏问率和无谓提问率。

**验收。** 建议新增 `test_agent_requirements.py`。配合 `test_agent_coordination.py`、`test_agent_read_batches.py`、`test_agent_parity.py` 和 `test_agent_parity2.py`，覆盖漏报检查、已有答案、部分回答、相反答案、用户改口、两种混批顺序、取消、上下文压缩与恢复。验证操作只按最新答案生效一次，明确任务不多弹卡，旧要求不跨会话生效。

## 阶段 4　核对交付结果并安全续跑

**任务完成判断。** 普通模式已有任务记录。`goal_verification.py` 核对已收到的部分成功回执，无法单凭这一步发现从未执行的交付项。`controller.py` 可能在模型只说了下一步时就将任务标为完成。`deepseek.py` 对达到输出上限的回复已有续写机制，这与模型主动结束回复是两种情况。

**完成依据。** 用阶段 3 的交付项对照 `goal_verification.py` 的有效证据、工具回执和实时状态。页面、选区、导出或工程结果按各自契约核对。回执为空、后台刚启动、只有下一步描述都不能证明操作完成。仅需解释的问答可以用文字完成。不得靠末尾标点、特定词句或任务名称判断。

**续跑。** `deepseek.py` 保留对输出截断、请求失败和预算的原有保护。`controller.py` 对正常结束但仍有缺口的操作任务，把未完成项和最近证据带回当前任务，只继续缺少的部分。保留任务 ID、使用量、已确认决定和取消信号。后台任务仍在运行时等真实回执，避免反复请求模型。

**判断进展。** 复用 `task_state.py` 的 `is_progress()` 和 `no_progress`，按当前范围核对新证据、验收条件、错误解除与后台进度。请求编号、时间戳、重复摘要、交替失败和与目标无关的读取均不能重置计数。建议连续 3 轮纠错或续跑无实质进展后暂停，盲测时再校准。等待用户或后台计算不计入轮数。只要仍有进展，不另设固定续跑总轮数。保留已有用量上限和用户停止权。

**失败分类。** `runtime.py`、`recovery.py`、`deepseek.py` 与 `controller.py` 传递脱敏后的错误码、具体原因、是否执行及下一步。保留原始来源，禁止把所有 `not_authorized` 都显示为用户拒绝。

**恢复依据。** [`Recovery.after()`](../../bandscope/builtin/agent/recovery.py#L190) 目前把 `not_authorized` 直接标为停止，后续 [`_handle_error()`](../../bandscope/builtin/agent/controller.py#L1712) 又将它与用户取消一起收尾。建议改为按具体原因和执行证据分类。纠正目标时以会话已核验的绑定为准，模型刚提交的参数不能作为授权依据。

- 已确认未执行、当前绑定和授权仍有效、目标明确时，允许重新生成参数并复验。不得将用户明确指定的其他目标偷偷换成当前目标。
- 目标不明、权限缺失或授权撤销时停止相关动作，说明需要核对的目标或权限。用户明确拒绝时尊重选择，不重试该操作，不误报系统故障。
- 写入结果不明时先查现有产物与操作记录。确认已生效则复用，仍无法确认则暂停，禁止直接重复写入。恢复不会绕过自测、确认或资源冲突规则。

**验收。** 在 `test_agent_stream_recovery.py`、`test_agent_project_edit_and_retry.py`、`test_agent_evidence_and_review.py` 和 `test_agent_authorization.py` 补齐正常早停、连续截断、不同错误轮换、可修正参数、拒绝、撤权及写入后中断。多轮推进期间只出现一次实际写入。真实阻塞要有原因，主动叫停后不得自动恢复。

## 阶段 5　让对话、操作卡和浮标一致

**多会话定位。** 目前浮标汇总时错误优先，展开窗口时却只查找部分等待确认的会话。建议浮标颜色、提示文字和点击目标都从同一份待处理记录生成。点击时重新检查记录，避免跳到刚刚解决的事项。

**模型说明和系统提示。** 依赖阶段 1 的导航与阶段 2–4 的状态。`controller.py`、`deepseek.py`、`card_flow.py`、`cards.py` 和 `dialog.py` 保留与当前操作关联的模型正文。按会话、任务和事件去重。正文缺失或截断时，由 Harness 用已核实的进度、受阻原因和可选动作补一条说明。没有可靠结果就写明尚未确认。

**待处理事项。** 已发起的确认必须持续可见，处理或明确取消后才能撤下。区分可供点击的普通功能卡与真正等待用户决定的请求。操作卡出现时即使本轮模型请求结束，用户仍应知道在等什么。复用现有确认入口，不为补提示多发一次模型请求。用户操作后重查卡片版本和任务归属。

**恢复入口。** 当前窗口已有手动暂停、继续和重启后核对差异的流程。建议异常中断时保留已完成事项，按原因提供可用操作。继续前先核查是否已有结果和授权是否仍然有效。点击浮标只导航，不代替用户执行操作。

**浮标与窗口。** `runtime.py` 按同一组会话记录生成灯色、文案、待处理数量以及目标会话和消息标识。`pet.py`、`ui.py` 和 `dialog.py` 共用该结果。建议同级先处理等待最久的一项。点击时重新取目标，必要时越过搜索过滤，定位到消息或停靠卡，保留原草稿。只有用户点击才导航。

- 异常导致无法继续时亮红灯。等待确认、等待回答时建议使用黄灯并给出不同文案。定位顺序为异常中断、等待确认、等待回答。
- 自动纠错时亮橙灯并注明「正在恢复」，继续工作时转蓝。正常工作、未读消息或其他会话发来的低优先级更新不能覆盖更高优先级的待办。无待办时保持现有未读和空闲提示。

**验收。** 扩展 `test_agent_plugin_install_prompt.py`、`test_agent_cards.py`、`test_agent_window_phase5.py`、`test_agent_parity2.py`。覆盖只有工具调用、正文加卡片、卡片重绘、用户拒绝、双击、重复进入、恢复成功及失败。模拟多个会话同时等待，逐个解决后定位下一项。检查两种主题下的颜色与文字区分度。

## 阶段 6　集成、盲测和交付

**自动化。** 在仓库根目录分别运行以下 PowerShell 命令，各项检查退出码。基线和改动后的日志分开保存在 `.local/logs/`。分目录回归按 `docs/development/testing.md` 执行，单进程崩溃需单独记录并定位。

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests/builtin -t . -p 'test_agent*.py'
.\.venv\Scripts\python.exe -m scripts.validation.audit_agent_tools
.\.venv\Scripts\python.exe -m compileall -q bandscope plugins scripts tests start.py
$env:BANDSCOPE_INVARIANTS_STRICT = '1'
.\.venv\Scripts\python.exe -m unittest tests.architecture.test_pluginization_invariants
```

```powershell
$dirs = Get-ChildItem tests -Directory | Where-Object { $_.Name -notin @('__pycache__', 'support') }
foreach ($dir in $dirs) {
    .\.venv\Scripts\python.exe -m unittest discover -s "tests/$($dir.Name)" -t .
    if ($LASTEXITCODE -ne 0) { throw "回归失败 $($dir.Name)" }
}
```

**协议检查。** 覆盖分析和插件制作分别与普通、计划、目标搭配的六种组合。单测另查仅问答、无工具模型、流式与普通 JSON、内部检查工具不出现在 MCP 列表且不能按名调用。审计公开工具目录和授权矩阵保持原边界。更新离线替身以响应检查步骤，分别统计检查请求和业务请求，禁止设置跳过检查的测试分支。

**结果记录。** 按请求记录完成原因、是否截断、续写轮数、纠错轮数、实际进展和最终停因，分别统计检查开销、业务请求和等待时长。复核 [`agent_session_report.py`](../../scripts/diagnostics/agent_session_report.py) 对缺失字段的处理，区分未知和零。只保存诊断所需的脱敏字段。

**真实模型盲测。** 在获准调用的真实模型上，建议首批用 12 组未进入开发提示词的对照题，分析和插件制作各 6 组。每组包含一个确有关键歧义的版本和一个给足条件的版本。事先标注必问选择、可默认细节和预期交付，打乱顺序，固定模型、能力和授权设置。单独复测用户改口、委托默认及已有上下文的情况。

**判定。** 报告应问而未问、无需提问却中断、已答仍追问、答案未落地和假完成各自的例数及分母。记录额外请求、延迟与用量。出现越权、跨会话操作、重复写入或未完成却宣称完成时阻止验收。语义问题逐例复盘，修正规则后用新题重测，禁止把盲测题改写成专用提示。

**窗口验收。** 在真实桌面窗口中用至少两个会话验证左栏单击、搜索、新建、草稿、后台继续、操作卡与浮标定位。检查深浅主题和缩放后的手感，覆盖流式响应、后台计算、等待和错误恢复。离屏通过只能证明程序行为，不能替代桌面实测。

**交付记录。** 同步 `docs/development/agent.md`，新增模块时更新 `docs/architecture/repository-map.md`。在本文记录各阶段的修改、验证命令、结果、已有失败、未执行项和下一步。[计划索引](README.md)只保留入口。检查 `git diff --check` 和 `git status --short`，不提交本地数据、密钥或日志。

## 实施与验收记录（2026-12-20）

### 已完成修改

- **阶段 0 基线**：保留工作区既有未提交改动，基线 `test_agent*.py` 226 项 OK（35.254 s，`.local/logs/agent_baseline_tests.log`），`audit_agent_tools` 19 plugins / 100 tools / `missing: []`（`.local/logs/agent_baseline_audit.log`）。
- **阶段 1 运行中切换会话**：[`dialog.py`](../../bandscope/builtin/agent/dialog.py) `_sync_controls()` 保持 `sessions`、`fresh`、`search` 始终可用（工作模式锁仍保留）；`_bind_controller()` 切换时清理旧 `_event_queue` 与实时流式组件；`_tick()` 校验事件 `session_id` 归属。[`test_agent_window_phase5.py`](../../tests/builtin/test_agent_window_phase5.py) 更新 3 项禁用断言为可用，并新增 `test_sidebar_click_switch_while_active_states`（使用真实 `QTest.mouseClick` 覆盖运行/后台/提问/权限/恢复、草稿隔离、搜索过滤与模式锁）。
- **阶段 2 统一任务记录和状态来源**：[`task_state.py`](../../bandscope/builtin/agent/task_state.py) 为 `TaskRecord` 增加 `scope_version`、`assumptions`（与用户 `decisions` 严格分离）、`open_questions`、`deliverables`、`phase`、`stop_code`、`next_action`（旧记录安全默认加载），新增 `bump_scope_version()`、`set_phase()`、`classify_attention()`、`pick_primary_attention()`。[`sessions.py`](../../bandscope/builtin/agent/sessions.py) 标记 `check_requirements` 为不可重放。[`controller.py`](../../bandscope/builtin/agent/controller.py) 统一区分 `STOPPED`（用户取消）、`BLOCKED`（权限/撤销/写入不明/冲突）、`PAUSED`（瞬时中断或无进展可恢复）与 `DONE`（无待办且校验通过）。
- **阶段 3 强制需求检查**：新增无 Qt 依赖的 [`requirements.py`](../../bandscope/builtin/agent/requirements.py)，定义私有 `check_requirements`（不注册到公开 `TOOLS`、外部 MCP 或授权矩阵）；[`tools.py`](../../bandscope/builtin/agent/tools.py) 新增 `chat_toolset()`（仅内置聊天注入）；[`mcp.py`](../../bandscope/builtin/agent/mcp.py) 拒绝按名调用 `check_requirements`。[`controller.py`](../../bandscope/builtin/agent/controller.py) 在批处理与只读并发前强制执行 `evaluate_batch()`，支持同批提交检查，拦截两种混批顺序（`ask_user` 与依赖操作同批均返回 `executed=false`），校验 `task_id` / `scope_version` / 依据来源，回答提问递增 `scope_version`。[`prompts.py`](../../bandscope/builtin/agent/prompts.py) 更新普通模式积极澄清、自适应 1–3 题、澄清后直接执行与区分假设/决定的通用指引。
- **阶段 4 交付核对与安全续跑**：[`recovery.py`](../../bandscope/builtin/agent/recovery.py) 细分 `not_authorized`（区分用户拒绝 `user_declined`、已确认未执行的可修正目标不匹配、以及权限/政策拒绝）与 `write_unknown`。[`controller.py`](../../bandscope/builtin/agent/controller.py) 在正常早停且存在明确交付缺口或核对不一致时安全续跑，以 `is_progress()` 追踪进展，连续 3 轮无实质进展后暂停（`stop_code="no_progress"`）；可恢复工具错误进入橙灯 `recovering` 阶段，成功后转回蓝灯。
- **阶段 5 对话、操作卡与浮标一致**：[`pet.py`](../../bandscope/builtin/agent/pet.py) 新增 `RECOVERING`（深浅主题独立橙色，「正在恢复」呼吸灯），区分红（错误）、黄（等待确认/等待回答/待恢复）、橙（正在恢复）、蓝（工作中）。[`runtime.py`](../../bandscope/builtin/agent/runtime.py) 通过 `attention_items()` / `primary_attention()` 统一驱动 `_aggregate_pet_state()`、`waiting_sessions()` 与 `open_panel(focus_attention=True)`（点击时重算目标，按异常中断 > 等待确认 > 等待回答 > 待恢复排序，同级按等待最久）。[`ui.py`](../../bandscope/builtin/agent/ui.py) 浮标点击传 `focus_attention=True`。[`dialog.py`](../../bandscope/builtin/agent/dialog.py) 新增 `focus_attention()`（必要时清空搜索过滤并保留原草稿，仅导航不自动执行）。[`controller.py`](../../bandscope/builtin/agent/controller.py) 新增去重 Harness 兜底说明 `_ensure_fallback_notice()`。
- **诊断与测试适配**：[`agent_session_report.py`](../../scripts/diagnostics/agent_session_report.py) 缺失数值显示「未知」而非 `0`/`None`。新增 [`test_agent_requirements.py`](../../tests/builtin/test_agent_requirements.py)（17 项）。更新 [`test_agent_authorization.py`](../../tests/builtin/test_agent_authorization.py)、[`test_agent_read_batches.py`](../../tests/builtin/test_agent_read_batches.py)、[`test_agent_parity.py`](../../tests/builtin/test_agent_parity.py)、[`test_agent_parity2.py`](../../tests/builtin/test_agent_parity2.py)、[`test_agent_plugin_install_prompt.py`](../../tests/builtin/test_agent_plugin_install_prompt.py)、[`test_agent_project_edit_and_retry.py`](../../tests/builtin/test_agent_project_edit_and_retry.py)、[`test_agent_stream_recovery.py`](../../tests/builtin/test_agent_stream_recovery.py) 与 [`test_parity_flow_6_agent_sessions.py`](../../tests/integration/test_parity_flow_6_agent_sessions.py) 的离线模型替身响应 `check_requirements`（无跳过检查分支）。同步 [`docs/development/agent.md`](../development/agent.md) 与 [`docs/architecture/repository-map.md`](../architecture/repository-map.md)。

### 自动化验证结果

| 检查项 | 命令/日志 | 结果 |
|---|---|---|
| Agent 全量测试 | `tests/builtin/test_agent*.py`（`.local/logs/agent_green_244.log`） | **244 项全部通过**（41.826 s，含新增 `test_agent_requirements.py` 17 项） |
| 工具目录审计 | `scripts.validation.audit_agent_tools`（`.local/logs/agent_final_audit.log`） | **通过**：19 plugins, 100 tools, `missing: []`（无私有工具泄露） |
| 全仓编译 | `compileall -q bandscope plugins scripts tests start.py` | **通过**（exit 0） |
| 严格架构守护 | `BANDSCOPE_INVARIANTS_STRICT=1` `test_pluginization_invariants`（`.local/logs/agent_final_invariants.log`） | **53 项全部通过**（6.195 s） |
| 分目录回归 | `architecture`(53)、`core`(284)、`exporting`(230)、`kernel`(127)、`plugins`(213)、`processing`(167)、`release`(20)、`rendering`(213)、`ui`(85) | **全部 exit 0 通过** |
| `tests/integration` | 整目录单进程 exit `-1073741819`（Qt/VTK 离屏单进程异常）；按模块拆跑 17 个文件 | **17 个模块全部通过**（含更新后的 `test_parity_flow_6_agent_sessions` 3/3 OK，7.575 s） |
| `tests/builtin` 全量 | `.local/logs/regress_builtin.log` | 1783/1785 通过；2 项失败均在未改动的 [`test_calibration_plugin.py`](../../tests/builtin/test_calibration_plugin.py)（既有工作区 `theme.py` 将硬编码色值改为 `palette(window-text)` / `palette(link)` 所致，与本任务无关） |
| 空白/冲突检查 | `git diff --check` | **通过**（exit 0） |

### 发布回归补充（2026-12-20）

- 随 v2.0.3 发布前按目录重跑 **3,294 项全绿**：`builtin` 1,805、`integration` 97（直接通过，未启用 `BANDSCOPE_SMOKE=1`），其余目录与上表一致；日志 `.local/logs/regress-2.0.3-*.log`。
- 上表 2 项 `test_calibration_plugin.py` 主题样式断言已按当前 `palette(...)` 实现改为核对 `theme.card_title_qss()` / `field_label_qss()`，随 v2.0.3 发布；不再作为未结失败保留。

### 未执行项与下一步

- **真实模型盲测**：尚未在获准调用的真实模型上执行 12 组对照盲测（本机无授权在线模型凭据与盲测调用许可）。
- **真实桌面窗口验收**：尚未在真实 Windows 桌面 GUI 窗口中人工核对多会话左栏单击、搜索、新建、草稿、深浅主题与缩放手感及浮标定位动画。
