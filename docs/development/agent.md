# Agent 与 MCP 使用说明

BandScope 2.0 的内置助手是随附插件 `builtin.agent`（目录 `bandscope/builtin/agent/`），提供可选核心服务 `core.agent`，经 `ui.slot` 贡献顶栏「Agent」按钮（`anchor:tb.agent`）与状态栏悬浮灯珠（`anchor:status.agent_pet`），经 `ext.settings_pages` 贡献 `builtin.agent:settings` 设置页。助手分「处理分析」与「插件制作」两种工作模式，可使用内置「计划模式」「目标模式」与用户保存的 Skill；模型服务、会话、Skill、制作工程与 MCP 桥接都在该插件内实现，不依赖已删除的 1.x 单体或旧 Agent 界面模块。

## 启动入口与 MCP 桥接

- 源码模式：`python start.py` 启动主程序；`python start.py --agent-mcp <目标名>` 在创建 `QApplication` 前由 `start.py` 直接转发给 `bandscope.builtin.agent.mcp_bridge.main`（只创建 `QCoreApplication` 的 stdio 适配进程）。
- 冻结版：`BandScope.exe --agent-mcp <目标名>` 走同一个 `start.py` 入口。
- 内核引导路径 `bandscope.kernel.bootstrap` 也支持 `--agent-mcp`：`builtin.agent` 激活后通过 `register_agent_mcp_handler` 注册处理函数，由 `bootstrap.run_agent_mcp` 调用。
- 本机窗口与 stdio 适配进程通过 `WindowBridge`（`QLocalServer` / `QLocalSocket`）通信，不监听 TCP 端口；目标名形如 `bandscope-<48 位十六进制>`，由窗口启用 MCP 时生成。

## 使用内置助手窗口

点击顶栏「Agent」或状态栏灯珠打开对话窗口（`AgentDialog`）：

- **顶栏**：标题、模型服务下拉与「刷新服务」、可手动输入的模型下拉、思考强度下拉（`off` / `low` / `medium` / `high` / `max`，默认 `max`）、「新建会话」「导出会话…」。
- **外部 MCP 行**：显示启用状态与目标名、「启用外部 MCP」／「停用外部 MCP」、「复制配置」。
- **左栏「会话列表」**：新建、切换、重命名/导出/删除（右键菜单）、未读标记与「＋ 新建」「删除」按钮；切换会话只切换视图，不丢后台任务。
- **中栏**：顶部显示处理对象、数据源气泡（`数据源 · N ▾`）与「导出目录…」；任务恢复条在有未完成任务时显示「继续任务」「结束任务」；中间是对话流（流式 Markdown、可折叠推理过程与交互卡片）；底部是「模式」按钮（处理分析 / 插件制作）、「内置」下拉（无 / 计划模式 / 目标模式）、状态行（模式 · 状态 · 授权档位）、Skill 芯片行、输入框与「发送」「停止」按钮。输入 `Enter` 发送、`Shift+Enter` 换行，输入 `/` 弹出 Skill 候选列表。
- **右栏「工具历史」**：列出工具调用回执，选中查看详情。
- **悬浮灯珠**：位于状态栏 `anchor:status.agent_pet`，五态（空闲 / 工作中 / 等待确认 / 有新消息 / 需要检查），可拖动并记住位置，左键单击打开窗口，右键菜单可打开窗口、查看等待确认的会话或隐藏浮标；工作/等待/未读状态有呼吸动画。

### 设置 → Agent

设置窗口中的 Agent 页（`builtin.agent:settings`，分类 `anchor:settings.agent`）提供五个页签：

1. **模型服务**：保存多个提供商（名称、API 地址、模型与各自密钥），读取常用服务模型列表，设为当前或删除。默认服务地址 `https://api.deepseek.com`，默认模型 `deepseek-flash`。密钥只存当前用户的 Windows 凭据管理器：每个提供商一条通用凭据 `BandScope/Agent/ModelAPI/v2/<id>`，当前顺序与活动提供商在 `BandScope/Agent/ModelAPI/v2/index`，不写入普通设置；旧版本单条配置 `BandScope/Agent/ModelAPI/v1` 在首次使用时自动迁移。修改地址后需重新填写密钥；本机地址（`localhost` / `127.0.0.1` / `::1`）允许无密钥。
2. **限额与行为**：上下文窗口（默认 1,000,000 tokens，可调范围 8,000–10,000,000）、单回合最大步数（默认 0 不限）、会话 Token 上限（默认 0 不限）与「仅问答模式」开关（不读取或修改工作区、工程与文件）。模型单次回复上限 `OUTPUT_TOKENS = 8192`；上下文占用较高时自动压缩较早消息。
3. **授权与试用**：统一三档授权（每次询问 `ask` / 自动授权 `auto` / 始终允许 `always`，2.0 默认 `ask`），不提供按单个动作的授权开关；同时显示进程内试用插件风险条与「一键回滚」按钮。
4. **Skill**：只列出用户保存的 Skill，支持查看、编辑名称/简介/正文、重命名与确认删除；没有新建内置项。
5. **MCP**：启用/停用本地 stdio MCP 桥接、复制目标配置、查看状态与配对客户端。

### 三档授权

授权裁决的唯一权威是 `bandscope.contracts.agent.AUTHORIZATION_MATRIX`（`bandscope.kernel.policy.AuthorizationPolicy` 查表并叠加硬约束）：

- 只控制确认频率，不扩大数据源、目录、页型或工具范围；`ask` / `auto` / `always` 只改变 `READ`、`PROJECT_EDIT`、`FIX_CODE`、`SENSITIVE`、`EXPORT` 等操作是询问还是自动放行。
- `INSTALL`（永久安装插件 / 导出 `.bsplugin`）、`REPLACE_CORE_PROVIDER`（切换核心服务提供者）在任何档位都必须由用户界面点击确认，模型永不可自批；`CHOICE`（澄清、计划/目标/Skill 确认与选择卡）在任何档位都必须由用户选择。
- `FIRST_LOAD` / `RELOAD` 在 `auto` / `always` 下为条件自动（`auto_if_selftest`）：要求静态检查与离屏自测通过，且 `SelfTestReport.content_sha256` 与当前工程内容摘要一致（`bandscope.kernel.policy.SelftestEvidence`）；证据缺失或摘要变化时降级为询问并返回 `selftest_required`。
- 在设置页随时切换档位只影响后续裁决；配对的外部 MCP 连接在配对时固定档位与来源，不继承窗口之后的升档，撤销来源、换目录或关闭窗口会使旧授权失效。

## 两种工作模式

工具白名单由 `bandscope/builtin/agent/tools.py` 的 `toolset(work_mode, builtin, ...)` 生成，聊天界面、离线契约参考与 MCP 列表共用实时动态目录（内置工具 + 各插件经 `agent.tools` 贡献的工具）。

**处理分析（`analysis`）** 可用：`get_workspace`、`describe_page`、`observe_plot`、`measure`、`preview`、`commit_result`、`inspect_controls`、`operate_control`、`run_selection_edc`、`list_page_types`、`manage_view`、`create_result`、`export_1d`、`export_map`、`list_plugin_actions`、`describe_plugin_action`、`run_plugin_action`、`inspect_plugin_contracts`；用户选择一次性计算时可使用 `run_oneshot_code`；以及交互工具（`ask_user`、`present_plan`、`update_goal`、`propose_skill`）与后台任务工具（`task_status`、`task_stop`）。插件动作由实时目录决定：`list_plugin_actions` 列出内置与插件贡献的工具及其参数说明，`describe_plugin_action` 按 `tool_id` 查看声明，`run_plugin_action` 按 `tool_id` 与 `params` 调用；声明来自 `AgentToolContribution`（`op_class` 查授权矩阵）。

**插件制作（`authoring`）** 可用：`inspect_plugin_contracts`（每次调用实时解析 `bandscope/contracts/` 与槽位/锚点表，给出 2.0 契约签名、扩展点、2D/3D 交互原语与范例）、`list_projects`、`find_project`、`read_project_file`、`write_project_file`、`delete_project_file`、`diff_project`、`check_project`、`test_project`、`test_plugin_interaction`、`load_project`、`reload_project`、`rollback_project`，以及交互与任务工具。工程只操作当前绑定作品，不能改主程序、安装目录或其他插件；安装、导出与选择外部文件夹只由用户点击。制作工程默认放在插件数据目录 `projects/`（Agent `ProjectService`），内核 `ProjectStore` 默认工程根为 `default_project_root()`（`%LOCALAPPDATA%\BandScope\plugin-projects`，可用 `BANDSCOPE_PROJECT_ROOT` 覆盖）；也可在「设置 → 应用管理 → 插件管理」的「制作工程」页或「从文件夹导入」管理。

`check_project` / `check_project_directory` 只做静态检查（清单、入口、路径、语法、链接、大小、依赖与 2.0 兼容性），不导入插件 Python。`test_project` / `test_plugin_interaction` 调用 `bandscope.kernel.selftest_runner.run_selftest`，在离屏子进程运行工程声明的 `tests/selftest.json` 数值自测与 `tests/ui_selftest.py` 离屏交互自测（Job Object 限额、临时副本与临时设置目录，合成数据），没有声明时如实报告 `not_run` 并列出已完成检查，隔离不可用时不降级。插件卡的测试状态绑定当前工程内容 SHA-256，内容改变后旧结果作废。`load_project` / `reload_project` 走 `bandscope.kernel.trial.TrialManager` 的窗口内试用：每个插件 ID 同时只挂一个实例，同 ID 已安装插件被临时替换，结束试用或关闭窗口恢复；加载失败自动回滚上一份成功副本。详见[插件开发](plugins.md)。

### 卡片与内置 Skill

对话卡片包括：**问题卡**（`question`，1–3 个问题，2–4 个有差别的选项，可自由填写）、**计划卡**（`plan`，内置「计划模式」下先提交计划，只有对当前卡片版本的明确动作才批准）、**目标进度卡**（`goal`，内置「目标模式」记录验收条件、证据与步骤，按可核验进展续跑，无进展/失败无变化/用量受限时暂停）、**权限确认卡**（`permission`，按授权矩阵需要询问或强制确认的操作）、**选择卡**（`choice`，功能缺口或路径选择）、**插件卡**（`plugin`，热加载/测试状态、安装/更新/导出与回滚等用户操作）、**Skill 预览卡**（`skill_preview`，模型只能提议，用户编辑并点击保存才写入）。对话中的卡片按同一 id 原位更新，历史保留可回看。

只有用户明确要求把已验证流程保存为 Skill 时，模型才用 `propose_skill` 提出预览；普通 Skill 存在 `%LOCALAPPDATA%\BandScope\agent\skills\<id>\SKILL.md`（稳定内部 ID 目录、临时文件加原子替换、改名不改 ID、损坏项单独提示并保留原件；测试可用 `BANDSCOPE_AGENT_HOME` 隔离）。不保存数据源/页面 ID、实验数据、绝对路径、密钥或历史授权。Skill 只作为任务说明，不能执行附带脚本或提升权限；两种工作模式与内置计划/目标模式可叠加使用，内置计划模式把可用工具收紧为只读集合。

### 会话、导出与一次性计算

- 会话由 `SessionStore` 以 JSON 落盘，Agent 运行时放在插件数据目录 `data_root/plugin-data/builtin.agent/sessions/`（`SessionStore` 单独使用时默认 `%LOCALAPPDATA%\BandScope\agent\sessions`，可用 `BANDSCOPE_AGENT_HOME` 覆盖）。内容是可见对话、发给模型的历史、token 与每轮元数据、可选的 `work_mode`、任务与卡片条目以及系统提示，不含密钥、数据源别名和导出目录。关闭或重启后会话保留；删除会话不删除制作工程。
- 会话右键「导出…」打开预览与确认对话框，由 `bandscope.builtin.agent.export` 生成脱敏压缩包，包含六个文件：`manifest.json`、`session.json`、`session.md`、`tools.json`、`note.txt`、`README.txt`。导出前把密钥、URL 凭据、绝对路径与邮箱替换为占位符；单个字符串超过 64 KB、整包超过 64 MB 的部分截断；不修改或删除原会话，不上传任何内容。开发侧可用 `python scripts/diagnostics/agent_session_report.py <压缩包>` 汇总（`--timeline` 逐条时间线，`--json` 机器可读）。
- **一次性计算**（`run_oneshot_code`）：只有“现有内置工具、已加载插件动作与已有操作都无法完成”且用户选择一次性计算时可用。它只走经验证的受限进程（Windows AppContainer + Job Object，`bandscope/builtin/agent/sandbox.py` 复制解释器与数值依赖到一次性目录，受限读取授权输入），输入支持 `curve` / `curves` / `map2d` / `volume3d` / `volume4d`（可指定范围、扫描帧与参考帧），输出由 `bandscope/builtin/agent/worker_output.py` 校验形状、坐标、单位、有效值、大小与无无穷值；隔离不可用或 verdict 不匹配时返回 `isolation_unavailable`，绝不降级为普通 Python 进程。它不创建插件工程，也不保存 Skill。

## 连接外部 MCP 客户端

此方式由外部客户端自行配置模型，BandScope 侧无需填写模型密钥。外部 MCP 经本地 stdio 适配进程连接当前窗口：在 Agent 窗口「外部 MCP」行或「设置 → Agent → MCP」点启用并复制配置，模板为：

```json
{
  "mcpServers": {
    "bandscope": { "command": "python", "args": ["start.py", "--agent-mcp", "<目标名>"] }
  }
}
```

冻结版使用 `BandScope.exe --agent-mcp <目标名>`。目标名一次有效；客户端首次 `initialize` 时在窗口内批准配对，配对会话锁定为处理分析模式（`McpSession.lock_to_analysis`）、复制配对时的授权档位，窗口之后升档不影响已配对连接。每个窗口单独启用，一次只连接一个客户端；断线、撤销连接、改变授权设置/目录或关闭助手后旧配置失效，需重新配对并更新客户端配置。外部通信只走 stdio，本机走 `QLocalSocket`，不监听 TCP 端口。

工具由实时动态目录生成（内置分析工具 + 已加载插件经 `agent.tools` 贡献的工具），包括：

| 工具 | 用法摘要 |
|---|---|
| `get_workspace` | 空对象；返回授权数据源、页面 ID、页型、焦点与可导出性。 |
| `describe_page` | `source_id` + `page_id`；返回版本 `revision`、轴标签/单位/范围、选区与可用动作。 |
| `measure` | 目标 + 版本 + `operation`（`stats`/`profile`/`peaks`/`map`/`scan`）；`ranges` 指定轴区间，或 `roi_axes` + `boxes` 指定多框，`units=index`（默认）或 `physical`；返回摘要与 `result_id`。 |
| `preview` | 原目标、版本与 `result_id`；可选 `image=true` 按当前权限发送一次性 PNG。 |
| `commit_result` | 预览引用 + `artifact`、判据 `criterion` 与 `request_id`；在用户确认后登记结果页（扫描曲线 `slice_dos`，整幅投影 `slice_yz`/`slice_xz`/`slice_xy`）。 |
| `observe_plot` | 目标 + 版本；三维主页可指定 `plane` 与绝对索引；可对上次图像 `image_id`/`panel`/`region` 复看（`zoom=true`）。 |
| `manage_view` | 目标 + `request_id` + `action`；支持 `new`、`new_blank`（Level 1 空白视图槽，满 6 格返回 `view_limit`）、`duplicate`、`open`、`activate_page`/`activate_view`、`bind`、`switch_source`、`close`、`swap`、`zoom`/`unzoom`、`rename`、`delete_page`、`refresh`。 |
| `create_result` | 经 `ext.page_types` 动态解析 `page_kind`，传 `parent_page_id`、`params`、`title`，可设 `open_view`/`activate`/`target_view_id`/`request_id`。 |
| `inspect_controls` / `operate_control` | 读取或操作当前页控件（`section` 可取 `main`/`widgets`/`canvas`/`denoise`）；`operate_control` 需 `request_id`、`control_id` 与字符串 `value`（选项、数字、布尔、`click` 或 JSON）。 |
| `run_selection_edc` | 目标 + 版本；`selection_ids` 可选，默认试算，`register=true` 需新 `request_id`。 |
| `export_1d` / `export_map` | 已登记页面 + 目标/版本 + `kind`、`fmt`、`filename` 与 `request_id`，经 `core.export` 写入已授权导出目录；不支持格式返回 `unsupported_format`。 |
| `list_page_types` | 列出 `ext.page_types` 当前注册页型及其显示名、数据源要求、画布类型与导出格式。 |
| `list_plugin_actions` / `describe_plugin_action` / `run_plugin_action` | 列出动态工具目录（内置 + 插件贡献）；按 `tool_id` 查看声明或经 `run_plugin_action` 以 `tool_id`、`params`、`request_id` 调用；不存在的工具返回错误码。 |
| `inspect_plugin_contracts` | 实时查询 2.0 契约、槽位/锚点、扩展点、交互原语与范例（只读）。 |
| `test_plugin_interaction` | 对制作工程运行数值与离屏交互自测，返回绑定内容 SHA-256 的报告。 |
| `run_oneshot_code` | 仅在用户选择一次性计算时可用；传 `request_id`、`inputs`、`code`、`params`、`outputs`。 |
| `task_status` / `task_stop` | 查询或停止当前授权范围内的后台任务；停止后迟到的结果被丢弃。 |

不同写入使用不同的 `request_id`；同一授权下重试相同参数复用成功结果，相同 ID 配不同参数被拒绝。MCP 参数错误沿用 JSON-RPC `-32602`，具体字段、原因和下一步在 `error.data` 中。配对会话在连接时固定为处理分析模式并复制配对时授权档位，不继承窗口之后的升档。

## 开发与测试

Agent 2.0 的自动化测试位于：

- `tests/builtin/test_agent_support.py`、`test_agent_sessions.py`、`test_agent_plugin.py`、`test_agent_parity.py`、`test_agent_parity2.py`、`test_agent_authorization.py`、`test_agent_authoring_e2e.py`；
- `tests/kernel/test_selftest_runner.py`、`test_policy.py`、`test_packaging_trust.py`、`test_projects_trial.py`（离屏自测、授权矩阵、打包信任与工程试用）；
- `tests/plugins/test_official_plugin_selftests.py`、`tests/plugins/test_official_plugins_integration.py`（官方插件自测与集成）。

运行方式与离屏规则见[开发与测试](testing.md)。旧文档中的 `scripts/validation/verify_agent*.py`、`verify_agent_dialog.py`、`verify_agent_pet.py`、`verify_agent_views.py` 等 Agent 验收脚本已随 1.x 模块退役而失效，属于 1.x 历史遗留、已失效（未删除，清单见 [Wave 5 旧脚本清单](../handoffs/wave5-legacy-scripts.md)），不要作为现行验收入口。

**未执行项**：真实 `deepseek-flash` 模型联调留给 Wave 6 / R11；冻结包内 Agent 窗口、真实模型对话与维护者人工视觉复核未在本文档记为已通过，由 R0 在 Merge Gate 5 按主记录验收。测试与用法中涉及的契约、服务与工具名以 `bandscope/contracts/` 和 `bandscope/builtin/agent/` 源码为准。
