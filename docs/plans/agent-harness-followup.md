# BandScope Agent 通用 Harness 第二轮改进计划

**状态**　已随 v2.0.5 发布；阶段 0–4 源码实现与自动化全量回归已完成（2026-12-21）。真实外部模型复测与桌面窗口人工视觉验收尚未执行，仍需保留待人工核验。

**目标**　Agent 只执行用户要求及其必要步骤。已有结果却缺验收依据时，先补证据。必要步骤缺少用户能补齐的前置条件时，提供可直接操作的卡片，补齐后自动继续。可选操作不能让主任务中断，继续原任务不能丢失已确认的效果，验收协议出错不能产生无限工具调用。

**范围**　复用现有 `TaskRecord`、`CompletionAssessment`、操作记录与 `Recovery`。改动集中在 `bandscope/builtin/agent/`，测试在 `tests/builtin/`。不增加按任务名称、页型、插件、数据集或用户原话匹配的分支、专用提示词或业务流程。不将本机对话、对象标识和实验数据纳入仓库。

## 复测发现与判断依据

2026-12-21 下午的本机复测中，用户提出两项要求并确认了操作方式，没有要求导出。以下是从工具回执和调用记录核实的行为。

| 观察 | 已定位的实现缺口 | 本轮验收目标 |
| --- | --- | --- |
| 两项操作已有成功回执，随后有三次目标更新报告部分依据不足 | `goal_verification.py` 从自由文本解析引用和数字，拒绝时只给出笼统的 `unsupported_evidence` | 明确缺的是哪个对象、版本、引用或事实，允许只补这一项 |
| 15:29:43 调用额外的 `export_1d`，目录未授权，未写出文件。界面只显示通用权限提示 | `requirements.evaluate_batch` 检查需求记录是否就绪，不能证明每个写入都服务于当前要求。默认授权错误会触发整轮停止 | 超出范围的写入在分派前跳过，即使用户已经授权目录也不执行 |
| 15:33:29 输入“继续”后，工具记录的任务 ID 改变，又出现需求检查及页面删除、重建 | `controller.send` 的恢复分支覆盖待恢复或暂停状态，受阻任务可能落入 `_begin_turn` 新建任务路径，只有部分字段被复制 | 原任务跨轮保留要求、证据、操作历史与重试状态，重新核对实际权限 |
| 恢复后两段分别出现 11 次和 8 次 `criteria_narrowed`，均涉及相同两个条件。中间有成功调用 | 条件原文必须逐字相同。`update_goal` 属于交互工具，绕过 `_continue_batch` 的 `Recovery.before`，结算却会调用 `Recovery.after` | 状态更新无需重写原文。无效更新有界，不能被无关成功或换措辞重置 |
| 15:35:07 验收通过 2/2，随后任务结束。期间有一次操作明确复用旧结果 | 首轮的复用机制已在部分路径生效。最终通过不能代表整个过程安全、高效 | 同时断言最终状态、写入次数、工具分派次数、模型请求次数和用户提示 |

失败调用的参数在 `deepseek.Turn._commit` 和 `sessions.tool_entry` 中会被清空。无法据此断言 19 次请求参数完全相同，也无法确认模型尝试导出的具体动机。上述任务 ID 变化可从会话核实，具体分支与额外写入之间的因果关系由阶段 0 验证。

## 阶段 0 · 从真实控制器复现并记录基线

使用脚本化模型、合成对象、内存工具计数器和临时会话，走 `ChatController.send → hold_batch → _continue_batch → settle → _finish_reply`。失败分支覆盖 `_handle_error`、重新输入继续指令、恢复按钮和进程重建。实际走到哪一层就记录哪一层，禁止只测独立的 `Recovery` 类。

- 模拟两项已生效的操作、一条待补证条件和无关写入。分别让写入具备权限、缺少前置条件。另设用户明确要求该写入的正例。
- 在三档授权下分别模拟已选目录和未选目录，记录操作确认卡、目录选择卡、后台投递和实际写入次数。再用另一种可由用户补齐的输入验证同一套等待与恢复逻辑。
- 重放条件更新失败、穿插成功读取、再次失败的序列。分别覆盖同批多次调用、连续模型请求和跨轮恢复。复测原始次数只作基线，不作为实现阈值。
- 保存最小脱敏轨迹。按任务、范围版本、条件、逻辑操作和调用关联，记录准入决定、是否实际分派、已生效次数、证据拒绝原因、暂停原因和模型请求量。不给失败参数解除脱敏。

**完成标准**　每个故障都能定位到第一次错误决定。能区分模型提出请求、宿主拦截、实际执行、复用结果四种情况。未复现的推断单列，不能当成已确认故障。

## 阶段 1 · 在工具执行前限制副作用，完整传递错误

**依赖阶段 0。** 责任文件为 `requirements.py`、`tool_dispatch.py`、`runtime.py`、`controller.py`、`recovery.py`、`deepseek.py`、`task_completion.py` 和 `dialog.py`。

1. **逐调用检查必要性。** 在解析真实动作、默认目标和操作类别后，实际写入、弹出授权卡或投递后台任务前，检查该效果对应的必需交付项或必要前置步骤。复用已确认需求、目标、允许的效果和可追溯的依赖。授权只决定能力边界，模型不能仅凭填入交付项 ID、追加自选检查或标成必需来扩大范围。
2. **限制辅助操作。** 优先复用已有回执和只读核验。新增持久产物、覆盖、删除、外发等需有可追溯的必要性。明确无关时返回已跳过且未执行的配对回执。用户明确要求的工作若缺少关键选择才询问。保留合理的等价替代方案，禁止为验收方便额外产生用户可见副作用。
3. **区分错误影响范围。** 由可信宿主在失败发生处提供稳定原因、是否执行、影响对象、用户可读信息和下一步。串行、延迟、插件包装和同批调用共用判断。将同一调用的失败详情传到任务、通知和恢复卡，不能只传 `recovery.stop` 的错误码，也不能取错另一调用的错误。只展示脱敏信息。
4. **保持授权边界。** 不把局部错误写入全局停止码。仅对已确认未执行且作用域明确的失败做局部处理。保留既有用户拒绝、权限撤销、调用方不符、未知写入和请求冲突保护。未知失败不能降级为可选成功。

| 情况 | 判定与用户反馈 |
| --- | --- |
| 无关或可选的操作未执行 | 不阻塞必需项，不要求用户为其授权，不自动重提。必要时在摘要说明跳过原因 |
| 必要步骤缺少用户能补齐的条件 | 按下述规则展示操作卡，保留已完成项，允许独立且已授权的工作继续 |
| 操作部分生效或结果未知 | 按实际效果复用，先核对未决部分，禁止通过改名、换工具或重试绕过 |
| 用户明确拒绝或全局授权失效 | 遵循原有拒绝与停止规则，不把未授权写成用户取消 |

### 阶段 1A · 用交互卡补齐必要的前置条件

**适用边界。** 只有在操作属于当前需求、宿主能确认相关步骤尚未执行、用户能通过现有界面补齐条件时，才进入交互等待。宿主按结构化原因选择交互方式，不依赖模型主动调用 `ask_user`，也不把所有 `not_authorized` 转成授权请求。目录选择是一个应用示例。

**先判必要性，再检查操作许可与执行条件。** 依据 [授权矩阵](../../bandscope/contracts/agent.py)，导出操作在“每次询问”和“自动授权”下都需用户批准。“始终允许”只免去操作确认，不能替用户决定写入位置。

| 场景 | 用户看到的交互 | 执行结果 |
| --- | --- | --- |
| Agent 自行追加非必要导出，任意档位 | 不弹确认卡或目录卡 | 跳过导出，继续原任务。即使已有目录也不写入 |
| 用户要求导出，目录已有效 | 前两档确认一次，“始终允许”不弹卡 | 满足授权后执行一次 |
| 用户要求导出，缺少有效目录 | 前两档先确认操作，获准后显示目录卡。“始终允许”直接显示目录卡 | 选择有效目录后自动继续原调用，无需重发指令 |
| 用户取消选目录或点击“跳过本次导出” | 显示“已取消本次导出，文件未写出，已有结果已保留” | 只取消该步骤，依赖文件的步骤标明未执行，独立工作继续。不能把导出标为成功或自动再次弹卡 |

**卡片示例**

> **请选择导出目录**
>
> 要把「结果名称」保存为「文件名」，还需要选择写入位置。文件尚未写出。
>
> [选择目录…]　[跳过本次导出]

1. **识别与等待。** 在 `runtime.py`、`tool_dispatch.py` 中区分可补齐的条件、策略拒绝和执行结果未知。优先在后台投递前检查。运行时发现条件已失效且确认未执行时，也返回同一结构化原因和 `executed=false`。由 `controller.py` 在进入通用错误处理前接管，挂起当前调用及其依赖。尚有独立工作时可继续，确实需要用户输入时再进入等待状态。等待不消耗重试次数，也不向模型轮询。
2. **界面操作。** `card_flow.py`、`cards.py` 和 `dialog.py` 负责卡片、按钮和本机选择器。复用现有目录选择与校验逻辑，区分有效选择、取消和路径无效。无效时在原卡说明原因，允许重新选择。路径只由用户通过宿主选择，不接受模型代填，不把本机完整路径发送给模型。
3. **原调用恢复。** 将卡片绑定到会话、任务、范围版本、调用、目标和参数。选择成功后复核实际目标、权限和条件。仍有效的本次批准不重复询问，批准失效时重新走授权流程。串行、授权回调和后台返回走同一处理入口。重复点击、迟到回调和过期卡不得触发第二次写入。原调用只结算一次。
4. **取消与失败。** 选择器取消和跳过按钮都只取消当前步骤。最终摘要区分已交付、已取消和仍受阻的要求。用户拒绝操作、全局撤权、目标越权或写入未知时，沿用原保护规则，不能借选择目录重新发起。无交互界面的调用方收到明确的未执行原因和下一步，不打开桌面卡片。

**完成标准**　无关写入的卡片、投递和写入次数均为 0。必要步骤缺少目录时只出现一张目录卡，选择成功后写入一次，取消后写入 0 次。无效选择可在原卡更正。用户等待期间不产生额外模型请求，独立工作不因本项缺少条件而失败。

## 阶段 2 · 统一受阻任务的继续入口

**依赖阶段 1 的错误分类。** 责任文件为 `controller.py`、`intent.py`、`task_state.py`、`sessions.py`、`operation_history.py` 和 `runtime.py`。

- 对同一会话和接收方的未结束任务，将文本继续、按钮继续、重启恢复归入同一决策。区分界面 `error` 和任务 `blocked`。先处理未答问题、批准和冲突卡，不能把普通“继续”当作同意授权或重做。
- 前置条件卡未解决时，输入“继续”定位到原卡，不新建任务、重复弹卡或代用户选择。重启后先核对原操作是否已生效，仅恢复仍需处理的条件，不沿用旧批准。取消决定随步骤保存，用户明确重新要求该操作时才重新发起。
- 保留原 `task_id`、`scope_version`、用户决定、必需项、证据、操作记录、未决效果及纠错计数。恢复时重验目标、版本、来源与当前授权。临时引用失效只补必要只读检查，不能据此重建原产物。对已核实效果再次申请写入时，先检查复用记录。
- 原因仍未解除且无独立工作时，直接返回具体阻碍，不重复请求模型或创建新任务。用户改需求才更新范围版本。明确新任务分配新 ID，终态任务不能复活，旧权限不随任务记录迁移。

**完成标准**　三种恢复入口都能保留同一任务身份。确认成功的原操作累计只生效一次，恢复不会无故删除或重建已有产物。用户明确要求的新副本仍可按授权执行。

## 阶段 3 · 分开管理验收条件、进度和证据

**依赖阶段 0 的拒绝样本和阶段 2 的稳定身份。** 责任文件为 `tools.py`、`requirements.py`、`goal_verification.py`、`task_completion.py`、`task_state.py`、`prompts.py` 和 `controller.py`。

1. **条件定义由宿主保留。** 首次登记保存稳定 ID、原始要求、交付关联、范围版本和必要性。新增显式的增量更新形式，只提交已知 ID、状态及证据引用。省略的条件保持原状。回执返回当前版本、受影响 ID、拒绝原因和最小修正示例，避免反复要求模型抄写整份条件。
2. **保持旧接口的防缩减保护。** 保留旧全量提交兼容路径。只改展示说明可作为备注，不覆盖原始条件。删除、替换必需项、改变目标、放宽限制或取消关联仍需有用户确认的范围变更。拒绝未知、重复、跨任务或过期 ID。不得仅凭语义相似度判定两个条件等价。
3. **以可归属的事实核验。** 为宿主接受的回执提供稳定引用。按要求、目标、版本和效果逐项核对，不能把 A 的成功标志和 B 的对象 ID 合起来认作 B 成功。保留旧文本作为说明，不用无关数字或词汇命中代替证据。事实由宿主核实，定性解释由模型完成。
4. **指出如何补证。** 区分引用不存在、对象不符、版本过期、事实缺失、证据冲突和仅缺说明。仅返回当前任务有权访问的引用与欠缺字段。引用有效就直接复用，缺正文只补正文，缺事实只查缺口。已满足时仅收尾，仍需回答或批准时保持等待。

**完成标准**　同一要求的状态更新无需重复原文。等价表述不触发重建或重复写入，真实缩减仍被拒绝。错误版本及跨对象证据不得通过。旧会话能读取，普通模式与目标模式判断一致。

## 阶段 4 · 给验收协议本身加上有界纠错

**依赖阶段 3 的条件身份。** 责任文件为 `recovery.py`、`controller.py`、`deepseek.py`、`task_completion.py`、`task_state.py` 和 `sessions.py`。

- 在交互工具分支前接入针对验收更新的检查，覆盖批次、直接执行和恢复。不要把用户回答、停止、撤权或必要确认一并封锁。由一个结算点计数，保证每个 `call_id` 恰好收到一次回执。
- 按任务、范围版本、未满足要求和相关目标计数，错误类型用于诊断。兼顾 `criteria_narrowed` 和 `ok=true` 但所需条件仍被拒绝的情况。只对受影响且未前进的要求计数。无关成功、交换条件顺序、更换请求号、短暂改措辞或切换错误码不能清零。
- 首次拒绝即返回可执行的修正信息。沿用首轮的三次无进展上限，明确为同一缺口连续三次无效提交，含首次。原样重复可直接拦截并计一次。第三次后不再为该缺口发起模型纠错请求，同批剩余调用配对返回未执行，仍允许独立工作。
- 收尾前重新计算验收。若现有可信证据已经满足原要求，无需模型重复声明。若确有缺口且没有独立工作，暂停并说明原因。仅在相关新证据、有效目标变更或前置条件修复后允许继续。单纯刷新界面和输入“继续”不能重置计数。

**完成标准**　同一缺口不能再次产生 11 次加 8 次的拒绝序列。第三次无进展后，对该缺口的额外模型纠错请求为 0。合法修正可以恢复，独立项与用户控制始终可用。

## 阶段 5 · 回归与交付

| 测试入口（`tests/builtin/`） | 必测组合 |
| --- | --- |
| `test_agent_requirements.py`、`test_agent_authorization.py` | 必需或额外操作 × 三档授权 × 有效或缺失目录。检查卡片顺序和执行次数，覆盖显式拒绝、全局撤权、插件嵌套和后台分派 |
| `test_agent_sessions.py`、`test_agent_operation_history.py`、`test_agent_task_access.py` | 受阻后文本继续、按钮恢复、进程重建、旧会话、新任务隔离、部分成功与未知写入 |
| `test_agent_coordination.py`、`test_agent_evidence_and_review.py`、`test_agent_parity2.py` | 增量和旧全量协议、防缩减、错误关联、无关数字、已满足项复用、引用过期 |
| `test_agent_stream_recovery.py`、`test_agent_read_batches.py` | 长批次、跨模型请求、交错成功、恢复后计数、第三次停止、有效修复、调用回执一一配对 |
| `test_agent_cards.py`、`test_agent_window_phase5.py` | 选择后自动继续、无效选择原卡重试、关闭选择器、跳过、双击、迟到回调、等待时撤权与重启。通知、目标卡、恢复卡、会话列表与实际效果一致 |

**窗口验收。** 在未选目录的隔离会话中，分别验证必要导出和额外导出。检查“始终允许”时仍能选择目录，前两档批准后不会重复询问。选择临时目录后核对文件只生成一次。取消时目录内没有新增文件，已完成结果仍可用，后续独立步骤可继续。

用不同工具名、对象类型、参数顺序和任务表达运行同一组测试。对照首轮已有的授权、撤权、证据争议和防缩减断言，保留其安全含义。禁止依赖真实用户文件或外部模型。真实模型与窗口复测单独记录，不能用单元测试通过替代。

实施时按[开发与测试](../development/testing.md)执行以下检查。每项检查非零退出都需记录和处理。完整日志存入 `.local/logs/`。

```powershell
python -m unittest discover -s tests/builtin -t . -p 'test_agent*.py' -v
python -m scripts.validation.audit_agent_tools
python -m compileall -q bandscope plugins scripts tests start.py
$previousStrict = $env:BANDSCOPE_INVARIANTS_STRICT
try {
    $env:BANDSCOPE_INVARIANTS_STRICT = '1'
    python -m unittest tests.architecture.test_pluginization_invariants -v
    if ($LASTEXITCODE -ne 0) { throw '严格架构守护失败' }
    $dirs = Get-ChildItem tests -Directory | Where-Object { $_.Name -notin @('support', '__pycache__') }
    foreach ($dir in $dirs) {
        python -m unittest discover -s $dir.FullName -t .
        if ($LASTEXITCODE -ne 0) { throw "回归失败 $($dir.Name)" }
    }
} finally {
    $env:BANDSCOPE_INVARIANTS_STRICT = $previousStrict
}
git diff --check
git status --short
```

**交付记录**　2026-12-21 完成阶段 0–4 实现与阶段 5 自动化回归：

- **阶段 0（端到端复现基线）**：新增 [test_agent_harness_repro.py](../../tests/builtin/test_agent_harness_repro.py)，经真实 `ChatController.send → hold_batch → _continue_batch → settle → _finish_reply` 在未修改基线上复现全部 4 项问题（基线日志 `.local/logs/agent-harness-followup-baseline.log`：10 failures + 1 error，含非必要导出写盘、缺目录无卡片且落入 `error`、`BLOCKED` 输入“继续”换新 `task_id`、6 次 `criteria_narrowed` 全部绕过 `recovery.before`）。
- **阶段 1（副作用范围限制与错误详情传递）**：`requirements.py` 增加结构化 `deliverable_authorizes_effect` / `check_call_necessity` 与同 `scope_version` 防自扩约束；`controller.py` 在授权卡/目录卡/后台投递/执行前拦截超出范围的导出并返回配对 `skipped` (`reason="out_of_scope"`, `executed=False`)；`operation_history.py` 增补非执行码；`recovery.py` 区分局部跳过/可补齐前置条件并保存 `last_stop_details`；`deepseek.py` 在 `recovery.stop` 抛错时完整透传详情。
- **阶段 1A（前置条件交互卡）**：`runtime.py` 在 `export_dir` 缺失时保持 `error_code="not_authorized"` 兼容性并附带 `reason="directory_not_selected"`、`precondition="export_directory"`、`recoverable_by_user=True`、`executed=False`，另提供无副作用 `check_export_precondition`；`card_flow.py` / `cards.py` / `dialog.py` / `controller.py` 实现目录选择卡（`ask`/`auto` 先确认操作后弹卡，`always` 直接弹卡；无效目录留原卡报错重试；跳过/取消仅取消该步并保留已有结果；双击/迟到回调不重复写；配置变更即吊销；不向模型透传本机完整路径）。
- **阶段 2（统一受阻任务恢复入口）**：`controller.py` 对 `PAUSED`/`BLOCKED` 统一走 `restore_continue`，未解决前置条件卡时输入“继续”直接定位原卡且不新建任务或调用模型；`_begin_turn` 对未终态任务完整保留 `TaskRecord` 身份、交付项、条件、证据、操作历史与 `retry_state`，终态任务不复活。
- **阶段 3（验收条件定义、进度与归属证据分离）**：`tools.py` 为 `update_goal` 增补增量 `updates` / `evidence_refs` 且保留旧全量协议兼容；`goal_verification.py` 由 `add_evidence` 发放稳定 `ev_id`，`diagnose_evidence` 区分 `missing_evidence`、`forbidden_claim`、`ref_not_found`、`object_mismatch`、`stale_version`、`evidence_conflict`、`missing_fact` 并禁止跨对象拼凑证据（对外保留 `reason="missing_evidence"|"unsupported_evidence"` 并附 `detail_reason`/`missing`/`available_refs`）。`prompts.py` 同步说明增量更新写法。
- **阶段 4（验收协议有界纠错）**：`recovery.py` 独立持久化 `goal_gap_counts`/`goal_paused_gaps`/`goal_failed_digests`（不受无关工具成功或 `update_goal` 返回 `ok=True` 影响）；`controller.py` 在 `_handle_update_goal` 前接入 `check_goal_gap`，统一在 `_settle_one_call` 单点结算配对回执；连续 3 次无进展后暂停该缺口并先复核 `_assess_completion`。
- **阶段 5（自动化回归）**：新增 [test_agent_harness_followup.py](../../tests/builtin/test_agent_harness_followup.py)。2026-12-21 复核时在 `controller.py` 补齐两处前置条件卡边界（选目录后改走 `_process_tool_result` 以在等待期间授权降级时重新弹确认卡；跳过/取消导出时同步将匹配的 `export` 交付项标记为 `cancelled=True` 持久化防同任务静默重试），并补充 1 项回归测试。最新自动化检查结果：
  - `test_agent*.py`：291 tests OK（`.local/logs/agent-harness-followup-agent-tests.log`）
  - `python -m scripts.validation.audit_agent_tools`：`19 plugins, 100 tools, missing: []`（`.local/logs/agent-harness-followup-audit.log`）
  - `python -m compileall -q bandscope plugins scripts tests start.py`：通过
  - `BANDSCOPE_INVARIANTS_STRICT=1` 严格架构守护：53 tests OK（`.local/logs/agent-harness-followup-invariants.log`）
  - `BANDSCOPE_INVARIANTS_STRICT=1` 分段回归：architecture 53 / builtin 1835 / core 284 / exporting 230 / kernel 127 / plugins 213 / processing 167 / release 20 / rendering 213 / ui 85 均 OK；`tests/integration` 复核跑出现无关崩溃 `EXIT=-1073741819`（`faulthandler` 定位在 `bandscope/builtin/updates/controller.py:865 _show_message`，由异步更新检查失败回调在 `test_context_menu_targets_non_focused_view_and_deleted_target` 的 `process_events` 期间触发，未在本次范围修改；Agent 相关集成测试 `test_main_window_close_exits_agent` 与 `test_parity_flow_6_agent_sessions` 4/4 OK，此前 16:22 的同目录全量跑为 97/97 OK）
  - `git diff --check`：无空白错误
  - 发布预检（2026-12-21，v2.0.5）：严格模式架构守护 53 项；按目录全量回归 **3,344 项全绿**（architecture 53、builtin 1850、core 284、exporting 230、integration 97、kernel 127、plugins 213、processing 172、release 20、rendering 213、ui 85；integration 未设置 `BANDSCOPE_SMOKE=1` 直接通过）；`test_agent*.py` **292 项**通过；Agent 工具目录审查 19 插件、100 工具、0 缺失。
- **未执行项 / 遗留边界（需人工或后续确认）**：重启时未主动恢复内存中的 `_precondition_hold`（现有 `_restore_pending` 严格禁止跨进程重放旧 `Turn` 与旧批准，任务仍以 `PAUSED` 保留待确认恢复）、真实外部模型端到端复测、隔离桌面窗口下目录选择器人工交互与视觉验收、本机安装器/冻结包复核（本轮未改构建/打包/签名链路）。
