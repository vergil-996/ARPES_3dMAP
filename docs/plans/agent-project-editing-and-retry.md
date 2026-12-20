# BandScope Agent 第一阶段实施计划

2026-12-19 · **已完成离线实施与定向验收（待全目录分段回归与真实模型对照评估）**。本文是本阶段唯一状态记录。下文的接口、限额和通过标准均已按本阶段要求落地并经离线测试验证。

## 1. 交付目标与范围

第一阶段交付两条可独立验证的流程。

1. **在大文件里修一个局部问题。** 内置助手在当前制作工程中搜索函数、只读相关行、一次修改同一文件内的几处代码、回读并检查。即使整文件超过单次模型工具参数上限，也能完成修改。未选中的字节保持不变，用户能查看差异并恢复上一个修订。
2. **模型服务短暂失败后继续当前请求。** 允许安全重发时自动等待并重试。用户停止、授权变化、已经开始输出或提交状态不明时，禁止自动重发。上一轮已经执行的工具不得再次执行。

| 范围 | 本阶段交付 | 留在范围外 |
|---|---|---|
| 制作工程 | 新增 `search_project_files`、`edit_project_file`，扩展 `read_project_file`，接入现有授权、冲突、修订、插件卡与恢复流程 | 跨工程搜索、多文件事务、模糊替换、仅凭行号覆写、替换全部同名匹配、文件移动、自动安装或加载 |
| 模型请求 | 内置对话两种工作模式共用的主请求退避、取消、流完整性检查与最少诊断字段 | 模型能力配置、新供应商协议、切换模型、模型列表查询、历史压缩请求、MCP 客户端网络、工具执行层重试 |
| 其他 | 随上述改动补齐对应测试、目录审查与使用说明 | 科研自检、AST 增强、控制器拆分、批内并行、授权矩阵调整、版本发布 |

**已有约束。** [工具声明](../../bandscope/builtin/agent/tools.py)给整文件内容留了 262,144 个字符，[模型参数解析](../../bandscope/builtin/agent/recovery.py)限制整段 `function.arguments` 为 65,536 个字符，包含 JSON 外壳和转义。保留入口上限，工具说明明确两者区别。模型入口超限返回 `invalid_arguments / arguments_too_long`，制作模式提示缩小修改或拆分独立步骤，禁止截断后执行。既有整文件读写、创建和删除的参数及成功回执保持兼容。

## 2. 工程访问边界

| 调用方 | 搜索、分段读取 | 局部编辑 |
|---|---|---|
| 内置插件制作，普通或目标模式 | `READ` | `PROJECT_EDIT`，计为写操作 |
| 插件制作的计划模式，含待确认计划 | `READ` | 不提供，直接调用也拒绝 |
| 处理分析、仅聊天、外部 MCP | 不提供新增能力 | 不提供 |

- 只接受发起会话已绑定的 `project_id`。用户选择的工程和本会话成功创建后绑定的工程均有效。无绑定时引导选择或创建，不能从模型参数、其他会话或历史卡片推定授权。等待授权、冲突处理或后台搜索期间若解绑、换工程或撤权，旧请求不得写入或交付内容。
- 工具清单和实际执行入口都要校验。沿用[三档授权矩阵](../../bandscope/contracts/agent.py)，`ask` 按原流程确认，`auto`、`always` 仍检查工程边界及基线。现有 [MCP 会话](../../bandscope/builtin/agent/mcp.py)直接枚举运行时目录，须统一过滤 `catalog_for_mcp`、`tools/list`、`tools/call` 和直接调用。保留旧 MCP 工具面，旧读文件入口仅接受原参数，不顺带扩大或清退旧接口。
- 由 [ProjectStore](../../bandscope/kernel/projects.py)统一处理目录、路径和原始字节。路径使用工程相对路径和 `/`。拒绝绝对路径、盘符、上级目录、隐藏和保留路径、越界解析、符号链接与联接点，检查工程根、父目录及目标文件。扫描沿用忽略规则，禁止跟随链接、导入或执行工程代码。不得读取主程序、安装目录、其他工程及修订副本。
- 沿用工程上限 512 文件、64 MiB。新增能力只处理不含 NUL 的严格 UTF-8 文本，允许 UTF-8 BOM，单文件修改前后均不超过 2 MiB。全工程搜索跳过非文本和超大文件并分别计数。指定文件时明确报告 `unsupported_text` 或 `limit`。链接、越界、工程超限或扫描失败必须报错，不得伪装成零命中。
- 文件摘要取自生成回执的同一份原始字节，采用小写 SHA-256。分段读取、搜索结果的 `file_digest` 都代表整个文件。禁止将片段摘要、工程摘要或空串作为局部编辑基线。

## 3. 工具契约

新增字段严格按声明校验，拒绝未知字段、布尔值冒充整数及非法范围。成功回执含 `ok=true`、`project_id`。确定未执行的失败含 `ok=false`、`error_code`、`executed=false`，按需附 `reason`、`field`、`next_action`。下文的 `错误码 / 原因` 对应 `error_code` 和 `reason`。参数错误用 `invalid_arguments`，目标不存在用 `not_found`，越权用 `not_authorized`，不在错误中回显源码或绝对路径。行号和列号从 1 开始，列按 Unicode 字符计数，行范围含两端。

### 3.1 工程内搜索

`search_project_files(project_id, query, regex=false, path?, context_lines=1, max_results=20, offset=0)`

- `query` 为 1–256 个字符的非空白单行文本，默认区分大小写、按字面匹配。可用 `path` 限定单个文件。正则逐行匹配，须支持锚点、字符类、分组、分支及常用量词，不支持跨行搜索或替换。非法模式返回 `invalid_arguments / invalid_regex`。
- 每行只报第一个命中，按相对路径、行、列稳定排序。`context_lines` 为 0–2，`max_results` 为 1–50，`offset` 是跳过的命中行数，最小为 0。每条返回 `path, line, column, snippet, file_digest`，上下文每行最多 240 字符，围绕命中裁剪并标记省略。
- 回执含 `matches, project_digest, skipped, truncated, next_offset`。无命中返回空数组。按条数或 32 KiB 回执上限截断时只保留完整记录，`next_offset` 指向首个未返回命中，末页为空值。翻页发现工程摘要变化时从头检索。回执大小按紧凑 JSON 的 UTF-8 字节数计。
- 在后台执行扫描，复用取消信号。正则匹配总预算 2 秒，超时返回 `timeout / regex_timeout`，禁止将部分结果当成完整结果。实现须能中止单次耗时匹配，不能只让等待线程超时。先用最坏输入验证可中止性，未通过前不得开放正则模式或将该项标为完成。

### 3.2 分段读取

`read_project_file(project_id, path, start_line?, end_line?)`

- 两项都省略时保留原整文件行为。分段时两项同时提供，满足 `1 ≤ start_line ≤ end_line`，最多请求 200 行。末行超出文件时取到文件末尾，起点越界或文件为空时返回 `invalid_arguments / line_out_of_range` 并给出 `total_lines`。文件末尾换行不额外产生一行。
- 返回原有 `content, baseline, file_digest, project_digest, version, path`，增加实际 `start_line, end_line, total_lines, truncated, next_line`。`content` 不加行号，保留原缩进与换行，BOM 不计入正文。`baseline=file_digest`。
- 分段回执最多 32 KiB。按完整行截断，只有因大小上限未交付请求范围内的行时才设 `truncated=true`。`next_line` 为文件中下一行，到文件末尾为空值。首行单独超限返回 `limit / line_too_long`，不得返回残行。

### 3.3 单文件局部编辑

`edit_project_file(project_id, path, baseline, request_id, edits)`

1. 仅修改已有文件。`request_id` 必填，`edits` 含 1–8 个 `{old_text, new_text}`。旧文本必须含非空白字符，新文本可为空串表示删除。插入时把唯一锚点保留在新文本中。两者每项各不超过 8,192 字符，整次模型调用仍受 65,536 字符限制。
2. 所有旧文本都在同一原文上按字面精确匹配，区分大小写和缩进，不做自动去空格、正则、模糊或顺序连锁替换。每项恰好命中一次且各区间不相交。任一项失败则整组不写。返回 `error_code=invalid_arguments`、失败项 `edit_index`（从 1 开始）及原因 `no_match`、`multiple_matches`、`overlap` 或 `no_change`，提示扩大上下文或重读。
3. 保留 BOM 和匹配范围外的每个字节。插入的换行沿用该处原换行，缺省沿用文件首个换行，无换行时用 LF。原始行尾参与精确匹配，模型可直接复制分段读取的文本。
4. 通过授权及现有跨会话工程冲突裁决后，在同一工程写入保护范围内核对文件基线、计算替换结果、复核目标并提交。文件已改变返回 `conflict` 和当前文件摘要，必须重读，不能强行覆盖或自动改用整文件写入。无关文件变更不单独触发文件基线冲突。
5. 复用工程存储的原子文件替换与修订机制。一次成功只新增一个可恢复修订，返回 `path, replaced_count, file_digest, project_digest, revision, request_id`，不回传完整源码。刷新原插件卡、任务证据和工程摘要，旧内容的自测通过记录不得继续生效。需要差异时调用 `diff_project`。

**重复请求和中断。** 同一运行实例、同一会话内，以工具名和 `request_id` 对成功操作去重。相同参数返回原回执并标记 `replayed=true`，不得重复写入或新增修订。不同参数返回 `request_conflict`。授权和绑定检查先于回执复用。回放的旧摘要不能充当当前自测证据。

**写入结果未知。** 提交前记录工程、路径、原文件摘要和预期新文件摘要。文件已替换但快照或索引写入失败、回执丢失时，标记 `write_unknown` 并暂停后续依赖操作，不得填 `executed=false`。恢复时核对实际文件和对应新修订内的文件，两者均符合预期新摘要才确认成功。无法确认时保留待核实状态，不得仅凭文件存在判成功、声称已回滚或换编号重写。

**典型修复。** 搜索发现两个槽函数都有 `self.refresh()`。直接用该行作旧文本应返回 `multiple_matches`，修订数不变。读取目标函数附近的行，把函数签名和调用一起作为唯一旧文本，使用这次读取返回的文件摘要重新提交。成功后回读，确认另一个槽函数逐字节不变。

## 4. 模型主请求重试

重试放在 [Turn](../../bandscope/builtin/agent/deepseek.py) 完成上下文整理、组装主请求之后，范围只覆盖本次 `POST /chat/completions` 的传输。原有参数纠错、`finish_reason=length` 续写和工具执行各走原流程。重试不得重新进入整轮对话、重新取图或执行工具。

| 情况 | 要求 |
|---|---|
| 可以自动重试 | 无图片的主请求收到 HTTP 429、500、502、503、504，或能确认在发送请求前发生连接超时、拒绝连接、连接重置 |
| 禁止自动重试 | 附带图片、停止或撤权、服务或模型已切换、其他 HTTP 状态、证书错误、请求已发出但状态未知、已进入成功响应流、解析失败。不能判定发送阶段时按状态未知处理 |
| 流式响应中断 | 已收到文字、推理片段或工具参数后断开，不重发。异常断流或正常 EOF 却没有 `[DONE]` 和有效结束原因时返回 `incomplete_response`，不得分发残缺工具调用 |
| 次数与等待 | 初次加最多两次重试。两次分别等 0.5 秒、1 秒，各加 0–0.25 秒随机抖动。取该值与合法 `Retry-After`（秒数或 HTTP 日期）要求的等待时间中较大者，无效值忽略。单次需等待超过 5 秒或剩余预算不足则直接结束，禁止提前重试 |
| 时间与取消 | 在请求工作线程可中断地等待。连接、读取、等待共享主请求超时，并受本轮剩余时间约束，每次尝试前复核预算。停止、关闭或撤权须唤醒等待。按会话和轮次隔离增量与最终回包，旧请求迟到不得进入新一轮 |
| 计数与错误 | 一次逻辑请求只扣一个模型步骤，使用量按实际收到的用量记录，不推算未返回的费用。记录 `attempt_count, retry_wait_ms, last_retry_reason`，保留最终错误类别及 HTTP 状态。禁止记录密钥、请求正文、图片或原始错误响应 |

## 5. 实施顺序和责任文件

| 顺序 | 责任范围 | 完成条件 |
|---|---|---|
| 1. 固定边界 | [工具声明](../../bandscope/builtin/agent/tools.py)、[参数校验](../../bandscope/builtin/agent/recovery.py)、[运行时](../../bandscope/builtin/agent/runtime.py)、[MCP](../../bandscope/builtin/agent/mcp.py)、[目录审查](../../scripts/validation/audit_agent_tools.py) | 先写权限、超限与兼容测试。审查脚本按明确的新旧工具差集和读文件参数差异断言，保留其他工具与插件契约核对 |
| 2. 搜索与读取 | [工程服务](../../bandscope/builtin/agent/projects.py)、[工程存储](../../bandscope/kernel/projects.py)、[后台任务](../../bandscope/builtin/agent/jobs.py) | 完成只读流程、限额、可中断正则及跨会话隔离。工程内容和修订数均不变 |
| 3. 局部提交 | 工程服务与存储、[控制器](../../bandscope/builtin/agent/controller.py)、[冲突处理](../../bandscope/builtin/agent/conflicts.py)、[会话](../../bandscope/builtin/agent/sessions.py)、[提示词](../../bandscope/builtin/agent/prompts.py)、[导出](../../bandscope/builtin/agent/export.py) | 打通搜索、分段读取、局部编辑、回读、检查和修订恢复。提示模型优先局部修复。导出诊断时省略搜索片段、文件正文及新旧源码，含序列化的工具参数和响应 |
| 4. 请求恢复 | [模型传输](../../bandscope/builtin/agent/deepseek.py)、控制器与会话 | 按第 4 节注入故障，验证次数、取消、延迟回包和状态落盘。此项可独立验收 |
| 5. 集成验收 | [内核测试](../../tests/kernel/)、[随附插件测试](../../tests/builtin/)、[Agent 使用说明](../development/agent.md)、[插件开发](../development/plugins.md) | 下表全部有测试证据，完成目录审查、严格架构守护、分段回归和文档同步 |

共享的 `bandscope/kernel/projects.py` 由集成任务统筹，只承接通用的受限读取、基线复核、写入和修订一致性。搜索语义、编辑参数与模型策略留在 `builtin.agent`。若正则方案引入依赖或构建改动，由集成任务同步依赖与打包检查，补验源码及冻结程序的启动、正常搜索、超时与退出。沿用[模块地图](../architecture/repository-map.md)的分层。

## 6. 必须通过的验收

自动化全部使用临时工程、合成文本、可控传输和可注入时钟，禁止依赖真实模型、实验数据、注册表、已安装插件或实际等待退避时间。

| 编号 | 场景 | 可判定的通过条件 |
|---|---|---|
| A1 | 制作、计划、目标、分析、仅聊天、外部 MCP，三档授权与拒绝 | 清单和实调符合第 2 节，拒绝和跨工程调用零内容泄露、零写入。原有两参数读取、建项目及整文件写入仍通过 |
| A2 | 路径穿越、隐藏目录、链接及联接点、非 UTF-8、NUL、单文件与工程超限 | 工程外哨兵文件未读未改，跳过计数或错误码准确，无源码导入和新增修订 |
| A3 | 中文、同名函数、正则、零命中、超长行、分页、正则超时与取消 | 位置、上下文、排序与上限正确。工程未变化时连续翻页无重漏。超时工作真正停止，其他会话可继续 |
| A4 | 分段读取首尾、空文件、越界、截断、LF、CRLF、BOM、末尾无换行 | 行号和正文准确，按 `next_line` 拼回全文，任一段摘要等于原文件字节摘要 |
| A5 | 工具参数恰好 65,536 字符和超出一个字符。在超过该长度的合成 `entry.py` 中修两处独立问题 | 合法边界参数可解析，超限返回 `arguments_too_long` 且不执行。经模拟模型和真实控制器完成搜索、分段读、一次编辑、回读与 `check_project`。不调用整文件读写，逐字节比对预期文件，只有一个新修订，恢复后与原文件一致 |
| A6 | 零匹配、多匹配、重叠、第二项失败、过期基线、确认期间外部修改、两会话竞争 | 整组失败时没有本次写入或修订。相同基线的竞争写入最多一次成功。外部修改保留，旧确认不能放行新内容 |
| A7 | 重复请求、异参复用、快照故障、回执丢失、重启恢复 | 无重复修订，未知状态不自动重写。插件卡与证据绑定当前摘要，旧自测失效。导出包中搜不到预置源码标记 |
| N1 | 429 后成功、503 连续失败、发送前连接失败、合法和无效 `Retry-After`、时间不足 | 实际请求分别按策略执行，最多三次。验证等待区间、剩余超时、逻辑步骤及会话重开后的诊断字段 |
| N2 | 400、401、附图、请求状态未知、半段文本或工具流断开、正常长度截断 | 禁止重试的场景只发送一次，残缺调用执行零次，正常长度截断仍通过原续写回归 |
| N3 | 已有成功编辑后下一次请求遇 502，等待中停止、关闭、换服务、撤权或开启新轮次 | 成功恢复时编辑只发生一次。取消后无下一次发送，旧增量和回包不进入新轮次，另一会话不受影响 |

实施后从仓库根目录运行定向验证。

```powershell
python -m unittest tests.kernel.test_projects_trial -v
python -m unittest discover -s tests/builtin -t . -p "test_agent*.py" -v
python -m scripts.validation.audit_agent_tools
git diff --check
```

**完成判据。** A1–A7、N1–N3、定向验证全部通过，使用说明同步，集成前按[开发与测试](../development/testing.md)完成编译、`BANDSCOPE_INVARIANTS_STRICT=1` 严格守护及按目录分进程回归，涉及依赖或构建时补齐第 5 节的冻结验收。缺项标为待验收，失败标明现有问题或新增回归。把用例、命令、结果及未执行原因记回本文，日志保存在 `.local/logs/`。不得以工具目录通过替代实际调用验收。

**效果评估单列。** 固定模型、推理档、预算和初始合成工程，分别对比旧版与新版的小文件修复及超限文件修复，记录成功次数、输入输出 token、耗时、截断次数和误改数。真实模型对照未执行前，只报告离线功能结论，不宣称成功率或速度已提升。

## 7. 实施与验收记录

- **实施内容**（零新增外部依赖，无打包配置变更）：
  - 工具与边界：[tools.py](../../bandscope/builtin/agent/tools.py)、[recovery.py](../../bandscope/builtin/agent/recovery.py)、[mcp.py](../../bandscope/builtin/agent/mcp.py)、[audit_agent_tools.py](../../scripts/validation/audit_agent_tools.py) — 新增 `search_project_files` 与 `edit_project_file`，扩展 `read_project_file` 支持 `start_line`/`end_line`（保留整文件兼容与 MCP 旧两参数接口）；`function.arguments` 超 65,536 字符返回 `invalid_arguments / arguments_too_long`。
  - 工程存储与检索：[projects.py（内核）](../../bandscope/kernel/projects.py)、[project_search.py](../../bandscope/builtin/agent/project_search.py)、[projects.py（Agent）](../../bandscope/builtin/agent/projects.py) — 增加严格路径/链接/联接点/越界校验、2 MiB 严格 UTF-8 文本读取、按根目录加锁的 `replace_file_with_baseline`、`write_unknown` 严格快照报错及 `verify_edit_outcome`；正则搜索使用纯标准库线性时间可中止 Pike VM（先经 ReDoS 最坏输入及中途超时/取消验证，未引入第三方依赖）。
  - 编排、提示词、导出与持久化：[runtime.py](../../bandscope/builtin/agent/runtime.py)、[controller.py](../../bandscope/builtin/agent/controller.py)、[sessions.py](../../bandscope/builtin/agent/sessions.py)、[prompts.py](../../bandscope/builtin/agent/prompts.py)、[export.py](../../bandscope/builtin/agent/export.py) — 统一工程绑定/模式/计划模式/MCP/异步确认后二次校验、同会话同工具 `request_id` 去重与异参冲突、插件卡与自测证据失效、诊断包省略 `content`/`snippet`/`old_text`/`new_text`/`diff`（含序列化工具参数与响应）。
  - 主请求重试与流完整性：[deepseek.py](../../bandscope/builtin/agent/deepseek.py)、[controller.py](../../bandscope/builtin/agent/controller.py)、[sessions.py](../../bandscope/builtin/agent/sessions.py) — 仅针对无附图 `POST /chat/completions` 主请求，对 HTTP 429/500/502/503/504 及确认发送前连接故障最多重试 2 次（0.5 s / 1 s + 0–0.25 s 抖动、`Retry-After`、5 s 与剩余预算上限、可中断等待、轮次 epoch 隔离）；流式中断或无 `[DONE]`/有效 `finish_reason` 返回 `incomplete_response`；持久化 `attempt_count`/`retry_wait_ms`/`last_retry_reason`/`http_status`；异常识别兼容内核隔离插件类身份。
  - 文档与测试：[agent.md](../development/agent.md)、[plugins.md](../development/plugins.md)、[test_agent_project_edit_and_retry.py](../../tests/builtin/test_agent_project_edit_and_retry.py)（覆盖 A1–A7、N1–N3）。
- **已验证命令与结果**：
  - `.\.venv\Scripts\python.exe -m unittest tests.builtin.test_agent_project_edit_and_retry -v` → **10/10 OK**（3.227s）
  - `.\.venv\Scripts\python.exe -m unittest tests.kernel.test_projects_trial -q` → **7/7 OK**（0.312s）
  - `.\.venv\Scripts\python.exe -m unittest discover -s tests/builtin -t . -p "test_agent*.py" -q` → **181/181 OK**（37.654s）
  - `.\.venv\Scripts\python.exe -m unittest tests.integration.test_parity_flow_6_agent_sessions -q` → **3/3 OK**（7.648s）
  - `.\.venv\Scripts\python.exe -m scripts.validation.audit_agent_tools` → **19 plugins, 100 tools, missing: []**
  - `$env:BANDSCOPE_INVARIANTS_STRICT='1'; .\.venv\Scripts\python.exe -m unittest tests.architecture.test_pluginization_invariants -v` → **53/53 OK**（5.620s）
  - `.\.venv\Scripts\python.exe -m compileall -q bandscope/builtin/agent bandscope/kernel/projects.py scripts/validation/audit_agent_tools.py tests/builtin/test_agent_project_edit_and_retry.py` → **OK**
  - `git diff --check` → **OK**
- **未执行项及原因**：
  - 集成前全目录分进程回归（`tests/core`、`tests/processing`、`tests/rendering`、`tests/exporting`、`tests/ui`、`tests/plugins`、`tests/release` 等其余目录）：本次改动仅涉及 `builtin.agent` 与 `kernel/projects.py`，未改共享业务插件或 UI；建议合并前按 `docs/development/testing.md` 补跑。
  - 冻结程序验收：未新增依赖或修改构建脚本，本次未执行 PyInstaller 冻结验收。
  - 真实模型对照效果评估：未调用真实模型 API，不宣称成功率或速度已提升。
