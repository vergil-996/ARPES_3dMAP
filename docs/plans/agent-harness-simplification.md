# 精简 BandScope Agent 的 Harness

- **日期**：2026-12-23
- **状态**：设计已确认，待实施
- **目标**：让 BandScope Agent 在用户批准计划后继续工作，遇到可修正的工具错误时能自行调整，减少重复确认和意外停机；同时保持宿主授权、工程路径/基线安全边界与会话历史完整可追溯。

---

## 1. 已明确的设计范围与执行边界

### 1.1 范围原则

- **所有模式统一精简**：普通模式、计划获批后的执行和目标模式都由模型判断任务是否完成。Harness 只负责反馈工具的实际结果与错误，不替模型裁决任务是否达标。
- **插件制作与数据分析采用同一套规则**：工具报错后把结构化回执交给模型，由模型决定纠错、改用等效方法、继续其他步骤或向用户说明困难。科学测量结果与复核信息供模型和用户参考，Harness 不再据此强制终止任务或降级结论。
- **保留目标模式**：继续维护目标进度卡（`GoalCard`）并提示模型持续执行；取消宿主的强制证据匹配验收、反缩减拦截与连续失败停机，模型自行判断是否需要补充验证。
- **写入结果未知时由模型决定**：Harness 如实记录并反馈已知情况，模型可以回读、重试或继续其他步骤。Harness 不要求先回读，不锁定相关资源，恢复会话时也不因旧的未知写入记录阻止重试（接受直接重试可能产生重复结果的风险）。
- **重点核验两条插件制作实测路径**：
  1. 新建插件前分段读取参考工程失败，以及读取参考工程意外切换写入目标；
  2. 新建工程的清单校验失败被误报为「写入结果未知」并阻塞同回合修正重试。
- **当前仅完成设计定稿**：工作区中上轮中途停止的代码改动尚未验证，不作为已采纳方案（具体处置见第 5 节）。
- **已拍板的实现策略**：
  1. 直接精简现有实现，不保留新旧两套并存的 Harness；
  2. `operations.py:commit_result` 在存在未解决复核分歧或非 `supports` 复核结论时，进一步允许直接写入并仅附带参考元数据（`verification_status`、`review`、`unresolved_dispute`），不再返回 `decision_required` 暂停写入；
  3. 直接删除废弃模块（`requirements.py`、`task_completion.py` 及其他模块中的废弃封锁函数），不保留空壳兼容导出，仅在 `sessions.py` / `task_state.py` 保持历史会话 JSON 的向后兼容加载。

### 1.2 三方职责边界

| 责任方 | 负责内容 | 明确取消 / 不再承担 |
| --- | --- | --- |
| **模型** | 选择下一步工具、依据回执纠错、决定何时向用户提问、判断何时收尾、在目标模式下更新进度卡与结论 | 不再被强制填写 `check_requirements`、不再被宿主强行续跑或驳回 `update_goal` |
| **Harness（`controller.py` / `deepseek.py` 等编排层）** | 传递模型请求、校验 `call_id` 配对与参数 schema、把工具真实回执配对返回、更新卡片/进度、保存会话历史与操作事实记录（区分未执行 / 执行失败 / 结果未知） | 取消 Harness 去重、按失败次数锁定或停机、跨批次/跨会话资源封锁、强制需求检查、非必需导出拦截、无进展强制续跑与写后强制验收、额外方案审批 |
| **宿主与工具层（`runtime.py` / `projects.py` / `operations.py` / `kernel/policy.py`）** | 用户选择的统一三档授权（`ask` / `auto` / `always`）、`INSTALL` / `REPLACE_CORE_PROVIDER` / `CHOICE` 强制 UI 确认、数据源与导出目录边界、工程路径与文件基线校验、并行会话冲突协调、停止/撤权/用户设置的步数与 token 上限、各工具自身进程内去重 | 不扩大授权范围，不弱化文件基线与安全沙箱 |

---

## 2. 两条插件制作实测路径的根因与修复方案

### 2.1 路径 A：新建插件前分段读取参考工程失败 & 读取参考工程误切写入目标

**源码定位与根因**：

1. **整文件与分段读取规则不一致**（`bandscope/builtin/agent/runtime.py` `_check_project_boundary()`、`check_project_boundary()`）：
   - 整文件调用 `read_project_file(project_id, path)` 不进入 `_check_project_boundary()`，因此可以读取已有参考工程；
   - 分段调用 `read_project_file(project_id, path, start_line=..., end_line=...)` 与 `search_project_files(...)` 会进入 `_check_project_boundary()`，强制要求 `session.project_id` 已绑定且 `target_pid == session.project_id`，否则报错 `not_authorized / project_not_bound` 或 `not_authorized / project_mismatch`。
   - 同批并行读 `controller.py:_try_start_read_batch()` 与 `_read_batch_binding_valid()` 同样硬性比对 `session.project_id == project_id`。
2. **只读参考工程意外污染写入目标绑定**：
   - `bandscope/builtin/agent/sessions.py` 的 `PROJECT_TOOLS` 包含 `read_project_file` 与 `search_project_files`，导致未绑定写入工程时 `infer_session_project_id()` 会把刚读过的参考工程推断成当前会话工程；
   - `bandscope/builtin/agent/deepseek.py` 的 `Turn._accept_calls()` 对任意带 `project_id` 的工具调用都会覆写 `self._active_project_id`，把参考工程 ID 泄漏进参数修复提示（`current_project_id`）；
   - `bandscope/builtin/agent/card_flow.py` 的 `PLUGIN_CARD_TRIGGER_TOOLS` 包含 `diff_project` 与 `check_project`，在未绑定写入工程时 `controller._maybe_plugin_card()` 也会据此调用 `self.set_project(project_id)`。

**具体修复**：

- **统一只读工程规则**：在 `runtime.py:_check_project_boundary()` 与 `check_project_boundary()` 中，将 `read_project_file`（无论整文件还是分段）与 `search_project_files` 统一按「只读参考访问」校验：
  - 校验项：`not chat_only`、`session.work_mode == "authoring"`、外部 MCP 仍保留原 2 参数只读契约（拒绝 `search_project_files` / `edit_project_file` 及 MCP 分段参数）、`project_id` 合法且位于 `ProjectStore.root` 内（路径越界与符号链接仍由 `ProjectStore` 拦截）；
  - **不再**要求 `session.project_id` 已绑定或等于 `target_pid`。
  - 对 `read_batch`（`controller.py:_try_start_read_batch()` / `_read_batch_binding_valid()`）：允许对同一合法 `project_id` 的同批 `read_project_file` 执行只读批处理，不再要求它必须等于 `session.project_id`（仅在切换工作模式、撤权或绑定的目标工程变更影响写操作时失效）。
- **保持写入目标边界严格且不被只读切换**：
  - `edit_project_file`、`write_project_file`（写已有工程）、`delete_project_file`、`load_project`、`reload_project`、`rollback_project` 继续严格校验 `work_mode == "authoring"`、非计划待决态以及写入目标工程边界；新建工程（`write_project_file` 写不存在工程的 `plugin.json` 且 `baseline=""`）在成功创建后才绑定 `session.project_id`。
  - 从 `sessions.py:PROJECT_TOOLS`（用于推断写入目标）与 `PLUGIN_CARD_TRIGGER_TOOLS` 自动绑定逻辑中排除纯只读工具（`read_project_file`、`search_project_files`、`diff_project`、`check_project`）；
  - `deepseek.py:Turn._accept_calls()` 不再从只读工具参数覆写 `self._active_project_id`，仅使用控制器显式传入的已绑定写入目标 `session.project_id`。

### 2.2 路径 B：新建工程的清单校验失败误报为「写入结果未知」并阻塞修正重试

**源码定位与根因**：

1. **工具失败回执缺少 `executed=False`**：
   - `bandscope/builtin/agent/projects.py` 中 `_create_project()` 在 JSON 解析失败、`id != project_id`、`validate_manifest_payload()` 未通过（`error_code="manifest_invalid"`）时，以及 `write_file()` / `delete_file()` 在落盘前抛出 `ProjectError`（如 `not_found`、`conflict` 基线不匹配、`invalid`、`limit`）时，均未在错误回执中返回 `executed=False`。
2. **Harness 将未列举的错误码一律归类为 `unknown`**：
   - `bandscope/builtin/agent/operation_history.py` 的 `NO_SIDE_EFFECT_CODES` 未包含 `manifest_invalid`、`conflict`、`invalid`、`limit`、`content_changed`、`selftest_failed`、`selftest_required` 等编码；
   - `settle_operation()` 走兜底分支将它记为 `state = "unknown"`（`error_code = "manifest_invalid"`）；
   - `controller.py:_clear_intent()` 随即将 `task.pending` 中的 intent 标为 `status = "unverified"`；
   - 随后 `operation_history.check_duplicate()`、`recovery.py` 资源锁、`task_completion.assess_completion()` 与 `restore_continue()` 都会把它当作「写入结果未知」，误阻断修正重试或完成判定。

**具体修复**：

- **明确三态结果分类（未执行 / 执行失败 / 结果未知）**：
  1. **未执行（`not_executed`）**：工具在产生副作用前校验失败或被拒绝（`result.get("executed") is False` 或授权/参数/清单/基线/路径前置拒绝）。
     - 在 `projects.py` 的 `_create_project()`、`write_file()`、`delete_file()`、`edit_file()` 与 `read_file()` 中，所有落盘前校验错误统一显式返回 `executed=False`，并保留清晰错误原因（如 `manifest_invalid` 的 `problems` 与 `message`）。
  2. **执行失败（`failed`）**：工具已实际执行但返回明确失败（`ok=False`，且不是 `executed=False`，也不是 `write_unknown`），例如自测失败、激活失败且已回滚、明确未生效的运行异常。
  3. **结果未知（`unknown`）**：**仅在两种场景**标记为结果未知：
     - 工具显式返回 `error_code == "write_unknown"`（如 `ProjectStore.replace_file_with_baseline` 在原子替换边界发生未决 I/O 异常）；
     - 写入开始（`in_progress`）后进程崩溃/中断，没有收到工具回执。
- **不因任何历史失败或未知结果锁死重试**：删除 Harness 侧去重与资源封锁后，模型在同一回合收到 `manifest_invalid`（`executed=False`）回执，即可直接修正 `plugin.json` 内容再次调用 `write_project_file` 完成建工程。

---

## 3. 请求去重边界（删除 Harness 去重，保留工具自身去重）

### 3.1 删除的 Harness 去重逻辑

| 位置 | 当前行为 | 变更 |
| --- | --- | --- |
| `operation_history.py:check_duplicate()` & `build_reuse_receipt()` | 按 `request_id` 拦截参数冲突/复用，并按 `logical_key` 跨 `request_id` 擅自复用或返回 `write_unknown` | **删除** |
| `controller.py:_execute_tool()`（L2306–2327） | 调用 `operation_history.check_duplicate()` 拦截或复用回执 | **删除**；每次调用直接交给 `runtime.execute_tool()` |
| `deepseek.py:Turn.seen` & `execute_next()`（L1371–1380） | 按 `operation_key` 缓存已成功写入，新 `request_id` 重复参数时返回 `repeated_operation` | **删除** |

### 3.2 保留的工具自身去重与边界现状（如实透明，不在 Harness 伪造保证）

| 工具 | 进程内 `request_id` 去重 | 跨重启 / 其他防护 | 模型误发重复请求时的实际表现 |
| --- | --- | --- | --- |
| `edit_project_file` | **有**（`runtime._request_cache`，同 ID 同参复用 `replayed=True`，同 ID 异参返回 `request_conflict`） | 整文件 `file_digest` 基线校验（文件已变则拒绝） | 同进程同 ID 复用；新 ID 或重启后受基线校验保护（旧基线拒绝） |
| `commit_result` | **有**（`operations._idempotent` + `_committed_results[(result_id, artifact)]`） | 重启后内存临时 `result_id` 失效 | 同进程同 ID 复用；同 `result_id+artifact` 换 ID 返回 `repeated_operation` |
| `operate_control` | **有**（`operations._idempotent`） | 无跨重启缓存 | 同进程同 ID 复用；新 ID 按新操作执行 |
| `run_selection_edc` | **有**（`operations._idempotent`） | 无跨重启缓存 | 同进程同 ID 复用；新 ID 按新操作执行 |
| `run_plugin_action`（非 READ） | **有**（`runtime.execute_tool` 调 `operations._idempotent`） | 无跨重启缓存 | 同进程同 ID 复用；新 ID 按新操作执行 |
| `write_project_file` / `delete_project_file` | **无** | 文件/工程基线校验（修改已有文件时基线变化会拒绝） | 相同参数换新 ID 或重启后若基线仍匹配（或 `baseline=""` 新建），直接交给工具执行 |
| `export_1d` / `export_map` | **无** | `overwrite=False` + 目标文件已存在返回 `file_exists` | 同文件名不会静默覆盖，返回 `file_exists`；改名则写出新文件 |
| `create_result` / `manage_view` / `run_oneshot_code` | **无** | 视图上限（6 格 `view_limit`）等宿主规则 | 新 ID 按新操作执行，模型重复请求可能产生多份结果页/视图 |
| `load_project` / `reload_project` / `rollback_project` | **无** | 授权档位 + 自测摘要绑定 + 失败自动回滚 | 按宿主当前试用状态实际执行 |

---

## 4. 逐模块拆解：删除、精简与保留清单

按已确认策略**直接精简现有实现**，不并行维护新旧两套 Harness，直接删除废弃模块与函数（不留空壳导出），仅在会话反序列化路径保留历史 JSON 兼容。

| 模块（`bandscope/builtin/agent/`） | 删除的控制逻辑 | 精简 / 修改的内容 | 保留的核心能力 |
| --- | --- | --- | --- |
| `requirements.py` | **整模块移除**（或仅清理引用后删除）：取消私有工具 `check_requirements`、`validate_check_payload`、`apply_check_record`、`check_call_necessity`（可选导出范围拦截）、`deliverable_authorizes_effect`、`IMPACT_TOOLS` 阻断 | 仅在 `controller.py` 中处理「同一批工具包含 `ask_user` 时按序暂停等待用户回答」的既有 `_held_call` 机制（不额外发明拦截错误码）；`sessions.py` 保留 `"check_requirements"` 于 `_non_replayable` 列表以兼容加载历史会话 | 无（历史会话仍可安全加载） |
| `operation_history.py` | 删除 `check_duplicate()`、`build_reuse_receipt()`、`logical_key()`、`REPEATABLE_WRITE_TOOLS`、`reconcile_operation()` 的强约束逻辑 | 精简为纯观测性的写入记录辅助（或合入 `task_state.py`）：仅在写前记录 `in_progress`，写后按**五态**落账：`applied`、`partial`、`not_executed`、`failed`、`unknown`（仅 `write_unknown` 或中断无回执为 `unknown`），用于 UI/诊断与恢复时如实告知模型 | `extract_target`、`extract_effects`、`extract_artifacts`、`compact_operations`（仅作历史摘要与容量控制） |
| `task_completion.py` | **整模块移除**：取消 `assess_completion()` 基于 `executable_gaps` / `unverified_items` / `has_disputes` / `has_mismatches` / `criteria` 复验强制把任务拉回 `RUNNING` / `PAUSED` / `BLOCKED` 的判定 | 由 `controller.py` 的简明状态规则替代：模型返回最终文本且无未决卡片/后台任务/取消/撤权/致命错误 → 正常完成 `DONE` | 无（旧会话读取不依赖该模块） |
| `goal_verification.py` | 删除 `FORBIDDEN_EVIDENCE`、`diagnose_evidence()`、`evidence_supported()`、`evaluate_goal_reply_criteria()`（回复时强行降级 `PASSED`）、`verify_turn_outcomes()`（写后阻断/争议强停）、`evaluate_update_goal()` 的证据驳回与 `criteria_narrowed` 硬拦截 | 精简 `update_goal` 处理为纯进度记录：接受模型提交的 `criteria` / `updates`、`status`（`continue`/`complete`/`blocked`）、`reason` 与依据文本，更新 `TaskRecord.criteria` 并刷新 `GoalCard`；保留 `receipt_facts`、`receipt_refs`、`goal_artifacts` 供进度卡展示真实产物定位按钮 | 产物收集与 `GoalCard` 展示（保留模型结论 + 真实工具回执） |
| `recovery.py` | 删除 `Recovery` 状态机封锁逻辑：`batch_failed_resources`、`unknown_write_resources`、`_has_ambiguous_unknown`、`_has_ambiguous_failure`、`_dependency_overlap`、`MAX_IDENTICAL_STREAK`、`recovery_limit`、`goal_gap_counts`、`goal_paused_gaps`、`goal_failed_digests`、`check_goal_gap`、`record_goal_outcome`、`export_state`/`load_state` | 保留无状态批准入与工具辅助：`admit()`、`_arguments()`、`_admit_receipt()`（含 `MAX_ARGUMENTS_CHARS` 与修复提示）、`fingerprint()`、`measurement_receipt()` | `call_id` 原子配对校验、JSON 与 schema 校验、结构化参数错误回执 |
| `deepseek.py` | 删除 `Turn.seen` / `repeated_operation`、`_validation_failures` / `MAX_VALIDATION_FAILURES` 硬停机、`self.recovery.stop`/`before`/`after` 门禁 | 仅保留每批 schema 错误表 `_admission_errors` 供 `admission_result(call_id)` 查询；采纳 `Turn.reconfigure(instruction, tools)` 支持计划获批后原回合切换工具集与提示词；`_accept_calls()` 不再从只读工具覆盖 `_active_project_id` | SSE/JSON 传输、发送前有界重试（`max_retries`）、上下文压缩（`_fit`/`_compact`）、用户配置 `steps`/`budget`/`deadline` 限额、`cancel_token`/`_guard_ok` 停止与撤权、多模态图片编码、`length` 截断续写、`report()` |
| `controller.py` | 删除：`_execute_tool` 中 `check_duplicate`；`_continue_batch` 中 `check_requirements` / `_req_decision` / `check_call_necessity` / `check_goal_gap` / `recovery.before` / `verification_protocol_limit`；`_finish_reply` 中 `_verify_turn_outcomes` / `_evaluate_goal_reply_text` / 自主续跑与 `no_progress >= 3`；`tick()` 中 `_plan_start_attempts` 强制催促与暂停；`_close_turn` 中 `_assess_completion` 覆写 `DONE`；`retry_state` 读写；`_recover_intents` / `restore_continue` 对旧 `unknown` 写入的阻断 | 1. **计划模式一次批准**：`plan_action("approve")` 调用 `_enter_plan_execution()` + `turn.reconfigure()`（移除 `present_plan`）后直接继续执行；恢复时经 `session.task_execution_plan()` 保持执行态；<br>2. **目标模式**：`_handle_update_goal()` 直接落盘模型结论与条件状态、刷新 `GoalCard`（附真实产物）；回复结束即尊重模型判定；<br>3. **未知写入与恢复**：`_before_side_effect` / `_clear_intent` 仅记事实状态；恢复会话时若有中断前 `in_progress`/`unknown` 记录，将其原文摘要注入恢复提示并展示在历史中，**不弹窗封锁、不阻止重试或继续其他步骤**；<br>4. **收尾**：`_finish_reply` → `_close_turn` 直接按正常完成（`DONE`）、用户停止（`STOPPED`）、异常/撤权（`PAUSED`/`BLOCKED`）流转 | 权限卡、提问卡、计划卡、冲突卡、前置条件卡（导出目录选择）、插件卡（安装/更新/试用仅用户点击）、Skill 预览卡、后台 deferred 执行、`read_batch`、并行会话切换、停止/暂停/恢复、浮标注意力状态 |
| `runtime.py` | 移除 `_check_project_boundary()` / `check_project_boundary()` 对 `read_project_file` 分段读与 `search_project_files` 的 `session.project_id` 绑定强制要求 | 统一整文件/分段读与工程搜索的只读边界校验；保持写/删/编辑/加载/重载/回滚对目标工程的严格校验；保留所有工具级 `_request_cache` 与 `_idempotent` | 统一三档授权裁决、`INSTALL`/`REPLACE_CORE_PROVIDER` 硬限制、数据源/导出目录校验、冲突协调、任务级产物授权、MCP 边界 |
| `projects.py` | 无删除 | 为 `_create_project()`、`write_file()`、`delete_file()`、`read_file()` 的所有前置校验失败统一补充 `executed=False` 与清晰诊断字段（如 `manifest_invalid` 的 `problems`） | `ProjectStore` 50 份修订快照、基线校验、静态检查、离屏自测、试用热加载与回滚 |
| `operations.py` | 删除 `commit_result` 中因 `review.status != "supports"` 或 `unresolved_dispute` 返回 `decision_required` 暂停写入的拦截分支 | 保留 `review_id` 归属/版本/同源有效性校验；复核结论非 `supports` 或存在未解决分歧时仍允许直接写入，并在回执与结果页 `params` 中附带 `verification_status="numeric_only_with_unresolved_dispute"`、`review` 与 `unresolved_dispute` 作为参考元数据；保持 `_idempotent`、`_committed_results`、测量/预览/复核证据输出不变 | 数值测量、预览与对照复核、结果提交、控件操作、选区 EDC |
| `sessions.py` & `task_state.py` | 不再由控制器写入 `retry_state` 锁状态或依赖 `is_progress()` 强制停机 | `PROJECT_TOOLS` 推断逻辑排除只读工具；采纳 `Session.task_execution_plan()`；`TaskRecord.from_dict()` 与 `Session.from_dict()` 保持向后兼容（安全读取旧会话中的 `retry_state`、`operations`、`no_progress`、`check_requirements`，忽略过时封锁字段） | 原子保存、历史清理、接收方隔离（`recipient_contexts`）、提问卡恢复 |
| `tools.py` & `prompts.py` & `mcp.py` | `chat_toolset()` 不再注入 `check_requirements`；清理 `prompts.py` 与 `deepseek.py` 中关于强制需求检查、写入未知禁重试、宿主强制验收 `update_goal`、计划获批二次停机等旧规则 | 更新 `prompts.py`：明确只读参考工程不影响写入目标、目标模式持续执行并自主决定是否验证、工具报错与未知写入由模型决定；`mcp.py` 移除对 `check_requirements` 的特判（未知工具自动拒绝） | 所有公开工具 schema、计划模式只读工具白名单、非视觉模型裁剪、MCP 协议兼容 |
| `cards.py` & `dialog.py` | 无破坏性删除 | `GoalCard` 继续展示 `goal` / `status` / `criteria` / `artifacts` / `usage`（核实其不依赖已删的 `rejected`/`executable_gaps`/`unverified_items` 字段）；`dialog.py` 保留历史错误码文案兼容 | 全部现有卡片交互与会话列表/工具侧栏 UI |

---

## 5. 工作区上轮未验证草稿改动的处置

当前工作区存在上轮中途停止、尚未验证的本地改动（`git status --short`），实施前须逐项清点处置（注意同工作区还有另一条「插件扩展能力」改动涉及 `contracts_introspection.py`、`bandscope/contracts/*`、`bandscope/kernel/*` 等，**本计划严禁覆盖或回退扩展能力任务的文件**）：

| 文件 | 上轮未验证改动摘要 | 本计划处置建议 |
| --- | --- | --- |
| `bandscope/builtin/agent/deepseek.py` | 新增 `Turn.reconfigure()` / `_set_tools()` / `_system_message()` | **采纳并继续精简**：保留 `reconfigure()`，并按第 4 节删除 `Turn.seen`、`MAX_VALIDATION_FAILURES`、`recovery` 门禁及只读工具覆写 `_active_project_id` |
| `bandscope/builtin/agent/sessions.py` | 新增 `Session.task_execution_plan()` | **采纳并补充**：保留 `task_execution_plan()`，并按第 2.1 节修正 `infer_session_project_id()` 不因只读工具绑定写入目标 |
| `bandscope/builtin/agent/controller.py` | 新增 `_turn_context()`、`_enter_plan_execution()`、计划获批 `turn.reconfigure()`、`_plan_start_attempts` 催促暂停 | **部分采纳**：采纳 `_turn_context()`、`_enter_plan_execution()` 与 `turn.reconfigure()`；**删除** `_plan_start_attempts` 强制催促/暂停，并按第 4 节清理其余 Harness 控制逻辑 |
| `bandscope/builtin/agent/requirements.py` | 放松为可选工具，仅保留 `ask_user` 同批拦截 | **进一步按本计划移除**：完全删除 `check_requirements` 与 `requirements.py` |
| `bandscope/builtin/agent/recovery.py` | 放松了部分跨回合封锁，但仍保留 `unknown_write_resources`、`MAX_IDENTICAL_STREAK`、`goal_gap_*` | **按本计划进一步精简**：删除 `Recovery` 全部状态封锁，仅保留无状态 `admit()` 等工具函数 |
| `bandscope/builtin/agent/prompts.py` | 局部微调了普通模式与计划模式文案 | **按本计划统一重写受影响段落**，使提示词与精简后 Harness 行为完全一致 |
| `tests/builtin/test_agent_parity.py`、`test_agent_sessions.py` | 上轮新增的部分回归用例 | 实施阶段逐条复核：保留有效用例（如计划获批执行、恢复计划态），移除依赖已删约束的断言 |
| `bandscope/builtin/agent/contracts_introspection.py` 及其他非 Agent 文件 | 属于并行的插件扩展能力任务 | **保持原样，不触碰** |

---

## 6. 分阶段实施顺序

按以下五个顺序阶段直接精简现有实现，每个阶段结束后即可运行定向单测保持绿灯：

1. **阶段 1：工程只读边界统一与三态结果语义**
   - 修改 `runtime.py`（`_check_project_boundary` / `check_project_boundary`）、`projects.py`（前置校验错误统一带 `executed=False`）、`sessions.py`（`infer_session_project_id` 排除只读工具）、`deepseek.py`（`_accept_calls` 不以只读工具覆盖 `_active_project_id`）、`controller.py`（`_maybe_plugin_card` 与 `read_batch` 只读规则）。
   - 验证：路径 A（新建前整文件/分段读参考工程且不切写入目标）与路径 B（`manifest_invalid` 记为 `not_executed` 而非 `unknown`）通过。
2. **阶段 2：删除 Harness 去重与状态封锁**
   - 删除 `operation_history.py` 中的 `check_duplicate()` / `build_reuse_receipt()` 及 `controller.py:_execute_tool()` 的去重门禁；
   - 删除 `deepseek.py` 中的 `Turn.seen` / `MAX_VALIDATION_FAILURES` 及 `Recovery` 停机调用；
   - 精简 `recovery.py`，移除 `Recovery` 封锁状态机与 `retry_state` 持久化读写；保留 `admit()` / `_arguments()` / `_admit_receipt()` / `fingerprint()` / `measurement_receipt()`；
   - 精简 `_before_side_effect` / `_clear_intent` 为纯事实五态记录（`applied` / `partial` / `not_executed` / `failed` / `unknown`）。
   - 验证：同参数重复调用全部透传至工具并体现工具真实行为；连续失败不再触发 `recovery_limit` 或参数重试硬停。
3. **阶段 3：取消强制需求检查、强制完成验收、目标模式证据驳回与 `commit_result` 分歧拦截**
   - 直接删除 `requirements.py` 与 `task_completion.py`，并从 `chat_toolset` 移除 `check_requirements`；
   - 移除 `_finish_reply` 的自主续跑 / `no_progress` / `_verify_turn_outcomes` 阻断；
   - 精简 `goal_verification.py` 与 `_handle_update_goal()`：取消证据匹配驳回、降级与 `verification_protocol_limit`，保留进度卡更新与真实产物展示；
   - 修改 `operations.py:commit_result`：复核非 `supports` 或存在未解决分歧时允许直接写入并附带参考元数据（`verification_status`、`review`、`unresolved_dispute`），同步更新 `tools.py` 描述；
   - 简化 `_close_turn()` 状态收口逻辑。
   - 验证：普通模式、计划后执行、目标模式均由模型完成判定；目标模式报告完成与存在复核分歧的结果提交均不触发强制阻断、续跑或终止。
4. **阶段 4：计划一次批准、中断恢复如实反馈与提示词/文档同步**
   - 确认 `plan_action("approve")` 经 `_enter_plan_execution()` + `turn.reconfigure()` 在原回合无缝进入执行且不再出现 `present_plan`；移除 `_plan_start_attempts` 强制暂停；
   - 调整 `_recover_intents()` / `restore_continue()` / `_start_restored_task()`：如实把中断前的 `unknown`/`in_progress` 原始记录提供给模型与对话历史，不阻止模型回读、重试或继续其他步骤；
   - 同步更新 `prompts.py`、`deepseek.py` 提示词常量与 `docs/development/agent.md`。
5. **阶段 5：既有测试迁移、新增验收用例与全量验证**
   - 按第 7 节清理过时断言、补充新验收场景测试，跑完定向测试、架构守护与按目录全量回归。

---

## 7. 验收场景与验证计划

### 7.1 核心验收场景（自动化测试必须全覆盖）

| 编号 | 场景 | 预期行为 | 覆盖层次 |
| --- | --- | --- | --- |
| A1 | 新建插件前读取参考工程（整文件 + 分段 + 搜索） | 整文件与分段 `read_project_file` 采用一致的只读规则，均成功返回；读取参考工程不会绑定或切换 `session.project_id` / `_active_project_id`，随后仍可正常新建并写入目标工程 | `runtime` + `controller` + `sessions` |
| A2 | 新建工程的 `plugin.json` 清单校验失败后同回合修正重试 | 工具返回 `manifest_invalid`、`problems` 与 `executed=False`；记录状态为 `not_executed`（绝不误报为 `write_unknown`/`unverified`）；模型在同一回合修正后再次调用 `write_project_file` 成功创建工程 | `projects` + `controller` |
| A3 | 目标模式报告完成 | 模型调用 `update_goal(status="complete", ...)` 并回复最终结论；`GoalCard` 展示模型结论、条件状态与真实工具回执/产物；宿主不因证据匹配失败强制续跑、降级或终止，任务进入 `DONE` | `controller` + `cards` |
| A4 | 重复提交相同参数（同 ID 与新 ID） | Harness 不截留、不擅自复用或拒单，全部交给工具执行：`edit_project_file` 同 ID 返回工具自身复用回执（`replayed=True`），新 ID 按新请求交给工具；`write_project_file` 等无进程缓存工具按工具实际基线/逻辑执行并返回真实回执 | `controller` + `runtime` + `deepseek` |
| A5 | 中断后写入结果未知并恢复会话 | 模拟写前已落盘 `in_progress` 或工具返回 `write_unknown` 后会话中断；点击继续恢复任务时展示原始写入记录，不锁定资源、不要求先回读；模型可直接选择核实、直接重试或执行其他步骤 | `controller` + `sessions` |
| A6 | 计划模式批准后直接继续执行 | 计划待决期间仍只允许只读工具；用户点击批准当前计划版本后，同回合刷新为执行工具集并移除 `present_plan`，模型直接调用写工具继续，不再要求二次审批，且普通文本收尾不触发 `no_progress` 强停 | `controller` + `deepseek` |
| A7 | 工具连续报错与用户上限/授权守护 | 连续工具参数错误或业务错误（如多次 `invalid_arguments` / `empty_plot`）不再因 `MAX_VALIDATION_FAILURES` 或 `MAX_IDENTICAL_STREAK` 意外停机，而是持续反馈给模型由其自行调整；但用户点击停止、撤权、超过用户设置的 `steps`/`session_tokens`、以及 `ask` 授权确认 / `INSTALL` / `REPLACE_CORE_PROVIDER` 硬限制仍严格生效 | `controller` + `deepseek` + `runtime` |
| A8 | 历史会话文件向后兼容 | 读取包含旧版 `check_requirements`、`retry_state`（含旧 `unknown_write_resources` / `goal_paused_gaps`）与旧 `operations` 的会话 JSON 时可正常加载，不报错、不把旧封锁带入新回合 | `sessions` + `task_state` + `controller` |
| A9 | 存在复核分歧时直接提交结果 | `preview(review=...)` 返回 `contradicts`/`inconclusive` 后调用 `commit_result`（无论是否携带 `review_id`），直接写入结果页并返回 `ok=True`，回执与结果页参数保留 `verification_status="numeric_only_with_unresolved_dispute"`、`review` 与 `unresolved_dispute` 参考元数据，不返回 `decision_required` | `operations` + `controller` |

### 7.2 既有测试文件的迁移盘点

实施时需逐一盘点并迁移以下受影响测试文件（只移除/改写针对「已删除 Harness 强控逻辑」的断言，保留授权、路径安全、并发、UI 与工具自身行为断言）：

- **重点改写 / 精简**：
  - `tests/builtin/test_agent_requirements.py`（迁移为验证不再强制 `check_requirements`、保留 `ask_user` 与宿主授权行为）
  - `tests/builtin/test_agent_operation_history.py`（移除 Harness 去重/封锁断言，改测三态记录与未知写入不阻塞重试）
  - `tests/builtin/test_agent_harness_followup.py`、`tests/builtin/test_agent_harness_repro.py`（清理 `check_call_necessity` / `verification_protocol_limit` / `evaluate_update_goal` 强制驳回用例，改为新边界验收用例）
  - `tests/builtin/test_agent_stream_recovery.py`（移除 `MAX_VALIDATION_FAILURES` 硬停与 `Recovery` 锁断言，保留流式传输、截断续写、取消/撤权、schema 提示）
  - `tests/builtin/test_agent_project_edit_and_retry.py`（更新分段读参考工程断言：不再期望 `project_not_bound`/`project_mismatch` 拒绝只读，而是断言读写边界分离与工具自身 `edit_project_file` 去重）
  - `tests/builtin/test_agent_evidence_and_review.py`（更新未解决复核分歧用例：改为验证直接写入并附带参考元数据，不再期望 `decision_required` 暂停写入；保留测量证据、所有权、版本失效与数值精度断言）
  - `tests/builtin/test_agent_parity.py`、`test_agent_parity2.py`、`test_agent_coordination.py`、`test_agent_task_access.py`（同步移除旧 `check_requirements` / `repeated_operation` / `no_progress` / `task_completion` 强控断言）
- **保持绿灯并核对回归**：
  - `tests/builtin/test_agent_authorization.py`、`test_agent_authoring_e2e.py`、`test_agent_cards.py`、`test_agent_chat_completions.py`、`test_agent_general_analysis.py`、`test_agent_model_capabilities.py`、`test_agent_plugin.py`、`test_agent_plugin_install_prompt.py`、`test_agent_project_delete.py`、`test_agent_read_batches.py`、`test_agent_sessions.py`、`test_agent_support.py`、`test_agent_window_phase5.py`、`tests/integration/test_parity_flow_6_agent_sessions.py`。

### 7.3 验证命令与人工验收边界

代码实施完成后按 [开发与测试](../development/testing.md) 执行：

1. 编译与严格模式架构守护：
   ```powershell
   python -m compileall -q bandscope plugins scripts tests start.py
   $env:BANDSCOPE_INVARIANTS_STRICT = '1'
   python -m unittest tests.architecture.test_pluginization_invariants -v
   Remove-Item Env:BANDSCOPE_INVARIANTS_STRICT
   ```
2. 定向 Agent 回归与工具目录审查：
   ```powershell
   python -m unittest discover -s tests/builtin -p "test_agent*.py" -t .
   python -m unittest tests.integration.test_parity_flow_6_agent_sessions -v
   python -m scripts.validation.audit_agent_tools
   ```
3. 按目录分段全量回归（逐目录独立进程，全部通过）：
   ```powershell
   $dirs = Get-ChildItem tests -Directory | Where-Object { $_.Name -ne '__pycache__' -and $_.Name -ne 'support' } | Select-Object -ExpandProperty Name
   foreach ($d in $dirs) {
       python -m unittest discover -s "tests/$d" -t .
       if ($LASTEXITCODE -ne 0) { throw "Regression failed in: $d" }
   }
   ```
4. **明确不以自动化替代的项目**：真实大模型（如 `deepseek-flash`）端到端插件制作与数据分析复测、桌面原生窗口人工视觉与交互验收，完成后另行如实记录，不提前标为通过。

---

## 8. 已确认决策与实施验收记录

- **已确认决策（2026-12-23）**：
  1. **直接精简现有实现**：不保留新旧两套并存的 Harness。
  2. **`commit_result` 复核分歧放开为参考元数据**：遇到非 `supports` 复核结论或未解决分歧时允许直接写入，并在回执和结果页参数中保留 `verification_status`、`review` 与 `unresolved_dispute` 供模型与用户参考，不再返回 `decision_required` 阻塞提交。
  3. **直接删除废弃模块**：删除 `requirements.py`、`task_completion.py` 及其他模块中的废弃封锁代码，不留空壳导出；仅在 `sessions.py` / `task_state.py` 保持历史会话 JSON 兼容加载。
- **实施与自动化验证记录（2026-12-23，改动未提交）**：
  - 阶段 1–5 已全部完成：已删除 `bandscope/builtin/agent/requirements.py` 与 `bandscope/builtin/agent/task_completion.py`，精简 `runtime.py`、`projects.py`、`sessions.py`、`operation_history.py`、`recovery.py`、`deepseek.py`、`goal_verification.py`、`operations.py`、`tools.py`、`mcp.py`、`prompts.py`、`controller.py`，同步 `docs/development/agent.md`，迁移既有 Agent 测试并补齐 A1–A9 自动化验收用例。
  - 编译检查：`.\.venv\Scripts\python.exe -m compileall -q bandscope plugins scripts tests start.py` 通过。
  - 严格架构守护：`BANDSCOPE_INVARIANTS_STRICT=1` 下 `tests.architecture.test_pluginization_invariants` 53/53 通过。
  - 工具目录审查：`python -m scripts.validation.audit_agent_tools` 通过（`19 plugins, 101 tools, missing: []`）。
  - Agent 定向与集成回归：`tests/builtin/test_agent*.py` 284/284 通过；`tests.integration.test_parity_flow_6_agent_sessions` 3/3 通过。
  - 按目录分段全量回归：`tests/architecture`（53）、`tests/builtin`（1852）、`tests/core`（284）、`tests/exporting`（230）、`tests/kernel`（138）、`tests/plugins`（213）、`tests/processing`（172）、`tests/release`（20）、`tests/rendering`（214）、`tests/ui`（85）全部通过；`tests/integration` 21/22 模块通过，仅 `tests.integration.test_parity_flow_2_slices_and_views` 在离屏环境下触发了 `bandscope/builtin/updates/controller.py:_show_message` 的 Windows 访问冲突（与本次 Agent 改动无关，工作区同时存在另一条插件扩展性改动线）。
- **未执行项**：
  - 真实大模型（如 `deepseek-flash`）端到端插件制作与数据分析复测未执行。
  - 桌面原生窗口人工视觉与交互验收未执行。
