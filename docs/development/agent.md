# Agent 与 MCP 使用说明

BandScope 2.0 的内置助手是随附插件 `builtin.agent`（目录 `bandscope/builtin/agent/`），提供可选核心服务 `core.agent`，经 `ui.slot` 贡献顶栏「Agent」按钮（`anchor:tb.agent`）与状态栏悬浮灯珠（`anchor:status.agent_pet`），经 `ext.settings_pages` 贡献 `builtin.agent:settings` 设置页。助手分「处理分析」与「插件制作」两种工作模式，可使用内置「计划模式」「目标模式」与用户保存的 Skill；模型服务、会话、Skill、制作工程与 MCP 桥接都在该插件内实现，不依赖已删除的 1.x 单体或旧 Agent 界面模块。

## 启动入口与 MCP 桥接

- 源码模式：`python start.py` 启动主程序；`python start.py --agent-mcp <目标名>` 在创建 `QApplication` 前由 `start.py` 直接转发给 `bandscope.builtin.agent.mcp_bridge.main`（只创建 `QCoreApplication` 的 stdio 适配进程）。
- 冻结版：`BandScope.exe --agent-mcp <目标名>` 走同一个 `start.py` 入口。
- 内核引导路径 `bandscope.kernel.bootstrap` 也支持 `--agent-mcp`：`builtin.agent` 激活后通过 `register_agent_mcp_handler` 注册处理函数，由 `bootstrap.run_agent_mcp` 调用。
- 本机窗口与 stdio 适配进程通过 `WindowBridge`（`QLocalServer` / `QLocalSocket`）通信，不监听 TCP 端口；目标名形如 `bandscope-<48 位十六进制>`，由窗口启用 MCP 时生成。

## 使用内置助手窗口

点击顶栏「Agent」或状态栏灯珠打开对话窗口（`AgentDialog`）：

- **顶栏**：标题、模型服务下拉与「刷新服务」、可手动输入的模型下拉、思考强度下拉（按当前模型支持档位展示，缺失偏好时显示「服务默认」且不覆盖原偏好；DeepSeek 官方格式保留 `off` / `low` / `medium` / `high` / `xhigh` / `max` 六档，默认 `max`，其中 `medium` 与 `xhigh` 在官方接口映射为 `high`）、「新建会话」「导出会话…」。
- **外部 MCP 行**：显示启用状态与目标名、「启用外部 MCP」／「停用外部 MCP」、「复制配置」。
- **左栏「会话列表」**：新建、切换、搜索、右键重命名、导出、归档或删除。搜索框旁的「已归档」可查看和搜索归档会话，右键可取消归档。右侧圆点表示未读或任务未完成，悬停可查看详情；任务运行或等待期间仍保持左栏列表、搜索与新建可用，切换会话只切换视图（保存并恢复各自草稿与卡片），不停止后台任务，仅锁定当前运行任务的工作模式切换。
- **中栏**：顶部显示处理对象、数据源气泡（`数据源 · N ▾`）与「导出目录…」；任务恢复条在有未完成任务时显示「继续任务」「结束任务」；中间是对话流（流式 Markdown、可折叠推理过程与交互卡片）；底部是「模式」按钮（处理分析 / 插件制作）、「内置」下拉（无 / 计划模式 / 目标模式）、状态行（模式 · 状态 · 授权档位）、Skill 芯片行、输入框与「发送」「停止」按钮。输入 `Enter` 发送、`Shift+Enter` 换行，输入 `/` 弹出 Skill 候选列表。
- **右栏「工具历史」**：列出工具调用回执，选中查看详情。
- **悬浮浮标**：六态（空闲 / 工作中 / 正在恢复 / 等待确认或回答 / 有新消息 / 需要检查），可拖动并记住位置；错误红灯、等待确认/等待回答黄灯（文案区分）、自主恢复橙灯、工作蓝灯。左键单击重新汇总全部会话并定位到最高优先级待办（异常中断 > 等待确认 > 等待回答 > 待恢复，同级按等待最久），必要时越过搜索过滤并保留原草稿，仅导航不自动执行操作；右键菜单可打开窗口、查看等待确认的会话或隐藏浮标。
- **精简执行边界**：普通模式、计划获批后的执行与目标模式均由模型依据工具真实回执决定纠错、改用等效方法、提问或结束任务；Harness 负责请求传递、回执配对、进度展示与历史记录（区分未执行、执行失败与结果未知），不做 Harness 级去重、按失败次数锁死或强制证据验收。宿主继续执行用户选择的授权档位、工程路径与文件基线校验，响应停止、撤权与用户设置的用量上限。
- **答复复核**仅处理能明确判定的矛盾。口述算式与预览值不符、断点恢复说明与已核实的文件份数或目录冲突、编辑后声称存在运行版本但回执和当前绑定工程均确认未安装且未试用时，宿主显示提示，让同一模型在原预算内重新作答一次。复核请求没有工具，不重做写入。工程状态不明、已切换工程或仅作假设时不据此推断实例状态。测试报告将这类自动复核、模型自行重试和外部独立验收分列。

### 设置 → Agent

设置窗口中的 Agent 页（`builtin.agent:settings`，分类 `anchor:settings.agent`）提供五个页签：

1. **模型服务**。点击「新增」，在「搜索供应商」中输入名称、别名或域名片段，点击匹配项或按回车选中，按 Esc 取消。前六项依次为 DeepSeek、月之暗面（Kimi）、智谱（GLM 普通 API）、MiniMax、OpenAI、Anthropic。月之暗面、智谱、MiniMax 优先使用国内服务。Coding Plan 和海外服务另有独立条目，请按密钥所属服务选择。
   - **预设供应商**只需选择供应商、填写 API Key 并保存。首个服务自动启用。已有服务可以切换、更新密钥或删除。选择另一家供应商会开始新建，保留原有服务。「模型与能力」可以查看地址、协议和默认模型，输入模型 ID 的部分文字即可筛选。对话窗口也支持在当前服务的模型中搜索。
   - **自定义供应商**允许填写显示名称、协议、基地址和模型 ID。Chat Completions 和 Responses 分别追加 `/chat/completions` 与 `/responses`，需要 `/v1` 时请在基地址中带上。Anthropic Messages 追加 `/v1/messages`，已有的末尾 `/v1` 不重复添加。保留网关路径前缀和大小写。基地址不能含终端路径、用户信息、查询参数或片段。远程服务须使用 HTTPS 和密钥。仅本机回环地址（`localhost`、`127.0.0.1`、`::1`）允许 HTTP 和空密钥。
   - **模型数据**来自 [models.dev](https://models.dev/api.json) 的随包快照，筛选支持工具调用和文本对话的模型。首三家默认使用 Chat Completions，MiniMax 与 Anthropic 使用 Messages，OpenAI 使用 Responses。点击「更新预设模型」可在本次运行内更新模型列表及能力，失败继续用已有目录。请求不包含密钥，只接受已知供应商相同地址和协议的数据。「获取模型列表」则使用当前凭据请求该服务，模型可用性取决于账号。
   - **密钥与旧配置**保存在当前用户的 Windows 凭据管理器（`BandScope/Agent/ModelAPI/v2/<id>` 与 `BandScope/Agent/ModelAPI/v2/index`）。旧版 `v1` 首次读取时迁移。无协议字段的旧服务作为自定义 Chat Completions 保留。更换地址或协议会清除暂存密钥和模型列表，远程服务需要重新输入密钥。
   - 覆盖项按 **服务 ID、协议、规范化完整基地址（保留路径前缀大小写）、区分大小写的模型 ID** 隔离，以摘要索引保存在 `agent/model_capabilities_v1`（不含密钥、完整 URL、请求头、图片或对话）；未保存服务的设置仅在内存有效。
   - 默认根据模型目录设置上下文、输出上限和视觉能力。用户覆盖优先。DeepSeek 默认 `deepseek-flash`，图片可随工具回执发送。MiniMax-M4 的 Chat Completions 兼容地址仍可使用。需要回传推理信息的接口只保留当前工具调用链所需字段，摘要不带历史推理字段。
   - 使用 Chat Completions 时还可选用 DeepSeek 兼容、通用 OpenAI 兼容、OpenAI Chat Completions 或纯文字预设。纯文字模式不使用工具、图片或推理扩展。预设与手动覆盖均标注「未实测」。
   - 支持配置 `tool_calling`、`vision`、`image_role`（`tool` / `user`）、`reasoning_format`（`omit` / `effort` / `deepseek`）、`effort_levels`、`response_mode`（`sse` / `json`）、`stream_usage`（仅 Chat Completions 流式请求）、`output_field`（仅 Chat Completions，`max_tokens` / `max_completion_tokens` 互斥）、`context_window`、`max_output_tokens`、`max_retries`（0/1/2）。提供「保存能力配置」与「恢复当前模型默认值」。
2. **限额与行为**：上下文窗口（默认 1,000,000 tokens，可调范围 8,000–10,000,000）、单回合最大步数（默认 0 不限）、会话 Token 上限（默认 0 不限）与「仅问答模式」开关（不读取或修改工作区、工程与文件）。单次回复默认最多 8,192 tokens。官方 MiniMax-M4 用 max 档制作插件时，思考和正文共享输出额度。有工程写入工具且未显式配置回复上限时，模型返回 `length` 后仅在本回合内依次提高到 16,384 和 32,768。仍受剩余上下文和会话预算约束，续写次数、权限和摘要上限不变。上下文占用较高时自动压缩较早消息。
3. **授权与试用**：统一三档授权（每次询问 `ask` / 自动授权 `auto` / 始终允许 `always`，2.0 默认 `ask`），不提供按单个动作的授权开关；同时显示进程内试用插件风险条与「一键回滚」按钮。
4. **Skill**：只列出用户保存的 Skill，支持查看、编辑名称/简介/正文、重命名与确认删除；没有新建内置项。
5. **MCP**：启用/停用本地 stdio MCP 桥接、复制目标配置、查看状态与配对客户端。

### 三档授权

授权裁决的唯一权威是 `bandscope.contracts.agent.AUTHORIZATION_MATRIX`（`bandscope.kernel.policy.AuthorizationPolicy` 查表并叠加硬约束）：

- 只控制确认频率，不扩大数据源、目录、页型或工具范围；`ask` / `auto` / `always` 只改变 `READ`、`PROJECT_EDIT`、`FIX_CODE`、`SENSITIVE`、`EXPORT` 等操作是询问还是自动放行。
- `INSTALL`（永久安装插件 / 导出 `.bsplugin`）、`REPLACE_CORE_PROVIDER`（切换核心服务提供者）在任何档位都必须由用户界面点击确认，模型永不可自批；`CHOICE`（澄清、计划/目标/Skill 确认与选择卡）在任何档位都必须由用户选择。
- `FIRST_LOAD` / `RELOAD` 在 `auto` / `always` 下为条件自动（`auto_if_selftest`）：要求静态检查与离屏自测通过，且 `SelfTestReport.content_sha256` 与当前工程内容摘要一致（`bandscope.kernel.policy.SelftestEvidence`）；证据缺失或摘要变化时降级为询问并返回 `selftest_required`。
- 在设置页随时切换档位只影响后续裁决；配对的外部 MCP 连接在配对时固定档位与来源，不继承窗口之后的升档，撤销来源、换目录或关闭窗口会使旧授权失效。

## 并行操作与恢复

**先确认数据源。** 在对话窗的「数据源」里勾选本会话需要使用的源。切换到另一张图不会自动扩大授权。收到 `not_authorized` 时核对会话、目标页和勾选项。收到 `stale_target` 时先读回目标和修订，重新核对测量条件。

**分别保留结果。** 多个会话共用后台资源。计算开始前检查排队和内存预算，完成时在界面线程再次核对任务、来源与页面。停止或撤回授权后，迟到的测量结果不会登记。重新勾选来源后请重新发起测量。

**同一页发生冲突时**，能独立处理的显示或去噪参数会用页面副本。复制页仍共享原始数据，提交定标须由用户确认。无法隔离的步骤会暂停，其他会话可继续。使用测量回执里的 `result_id`、原页面和修订提交。页面变化或目标不可用时，先重新测量。

**同一插件发生冲突时**，符合条件的编辑会产生独立草稿，本会话改为绑定草稿。核对 `forked_draft` 和新的 `project_id`，从草稿重新读取文件及摘要。检查清单和源码中写死的插件标识，重新自测后再试用。原有助手权限和试用实例不会自动转给草稿。替换另一会话正在试用的版本需要明确确认。

**结果已生成但暂时无法显示时**，保留 `page_id`，释放资源后用 `manage_view(action="open")` 重开。已登记且提供数据快照的后台页仍可按页测量或导出。画布交互和控件检查需要先绑定视图。

**导出文件时**，内置对话只需指定简单文件名，实际位置由用户在目录卡选择。不同对话可以各自确认同一个目录，已失效的旧卡不能把文件写进另一个目录。内置的单文件导出不会覆盖同名旧件。若写出后响应中断，宿主会核对本次提交的页面、格式、路径和内容摘要。无法核实时保留 `write_unknown`，不应直接重发、改名重试或改用另一格式。跳过目录卡表示取消该次导出。恢复任务时需要重新核对导出位置与文件内容。

换目录后继续上次导出，选择「核对原目录，只向新目录补缺」，再在系统对话框里选中原目录。宿主只读核对该任务中有写入记录的文件，保留当前导出位置。取消核对、目录不符或原件被改动时，任务等待进一步选择。同名旧件若没有相符的写入记录，不能充当已完成的交付物。确认继续后，仍须按提示勾选来源并批准缺项写入。

若文件已写出，但程序中断前没能保存成功回执，目录中会有一个无法确认归属的同名文件。请按卡片上的页面标题、文件名和字节数打开原件核对。内容正确可选择「我已核对内容，保留这份文件」，否则选择「内容不符，另存一份」或结束任务。确认前文件、目录或授权发生变化时需要重新核对。恢复统计分别列出由摘要核实的原件、用户决定保留的文件和本次新增文件。

按口述读数做简单加减时，助手会尝试核对回复中明确写出的算式。如果数值与算式冲突，当前请求预算允许时，助手会在不调用工具的情况下重新计算一次。无法给出一致结果时显示未完成。此项只覆盖短文本里可明确识别、单位一致的加减，无法证明读数、物理模型或定标正确。

当模型在一批操作中选用了当前菜单外的工具，整批都不执行。请求预算允许时，助手会按当前菜单重新选择一次，界面会显示提示。重新选择仍须遵循原有授权范围。拒绝导出某个页面的图或数据后，本轮改名、换格式或改走插件动作均不能重试该页同类导出，其他获准事项可以继续。

## 在分析模式下绘制三维场景

可以直接说「新生成一个视图，画一个 3D 欧洲中世纪城堡」，也可以指定坐标、尺寸和颜色绘制晶胞、晶格或实验几何示意。独立绘图无需加载数据或制作插件。新页面支持鼠标旋转、平移和缩放。要复用当前构图，可保存视图复现文件，或通过导出菜单保存 PNG 与场景 JSON。

助手先用 `inspect_plugin_contracts(topic="generic_scene3d")` 查看格式，再把图元交给 `create_result`。例如下面的调用会在新视图里画出三根柱体。

```json
{
  "request_id": "columns-1",
  "page_kind": "builtin:generic_scene3d",
  "title": "柱体阵列",
  "params": {
    "scene": {
      "objects": [
        {"type": "cylinder", "center": [-2, 0, 1], "radius": 0.5, "height": 2,
         "color": "#4084AA", "repeat": {"count": 3, "offset": [2, 0, 0]}}
      ]
    }
  },
  "open_view": true,
  "activate": true
}
```

坐标按 XYZ 排列，默认 Z 向上。图元支持长方体、球、圆柱、圆锥、点云、折线、箭头、标签和三角网格。参数曲面先离散成顶点与三角面。可选材质、不透明度、光源和接触阴影（`ambient_occlusion`）。省略相机时自动取景，指定 `camera.position` 时会按需后退以容纳全景，特写可设 `camera.fit=false`。图元通过 JSON 描述，不执行脚本或读取外部模型文件。分析工具每个数组最多 256 项，阵列展开后整页最多 1024 件。

独立绘图省略来源与父页，显式指定目标时仍按原有授权检查。用 `describe_page` 的 `scene_summary` 核对构件数量和类型。支持视觉的模型可用 `observe_plot` 查看重新渲染的整图。相机动作通过 `run_plugin_action` 调用 `builtin.display_controls:get_view_state`、`set_camera_pose` 或 `set_camera_preset`。场景几何没有强度数组，不能用来做能谱测量。

## 从普通对话制作插件

先告诉助手你在什么页面、经常要做什么、希望看到怎样的结果。例如“每次框选后显示平均能谱，做成一个能反复使用的工具”。如果平均和积分会产生不同的科研含义，请给一个小例子或说明单位。可以从普通对话开始，无需输入工程编号、路径或测试代码。

1. 看插件卡上的输入、效果和原数据是否会改变。新功能默认为「仅手动使用」。希望助手也能调用时，在卡上为相应功能选择「内置助手也能用」或「也允许外部助手使用」。制作和测试本身不授予调用权。
2. 等待合成样本检查，核对试用风险。试用会在主程序中以当前用户权限运行代码。离屏测试通过也不能保证代码安全。可取消，未安装仍能继续修改。
3. 继续对同一作品说明变化，例如“改成积分，标清单位”。如有同名作品，核对来源、上次修改和预览。工程有变动就需要重新检查。扩大调用范围要等新版实际生效，收窄会先限制当前试用副本。
4. 关注正在运行的版本。新版本激活失败时，宿主尝试恢复上一份工作副本，保留待修工程。若恢复也失败，先检查运行状态。主动恢复只退回一份成功副本，不覆盖编辑中的工程。结束试用后可恢复已安装版。

明确要求补全已有 Python 文件时，宿主会核对改动是否保留原有的公开函数和类名。若你需要更名或更换入口，请单独说明。限定范围的文件编辑已完成后，单说“继续”会显示上次写入的文件并请你说明下一步，不会自行扩大改动或开始试用。

## 两种工作模式

工具白名单由 `bandscope/builtin/agent/tools.py` 的 `toolset(work_mode, builtin, ...)` 生成，聊天界面、离线契约参考与 MCP 列表共用实时动态目录（内置工具 + 各插件经 `agent.tools` 贡献的工具）。

**处理分析（`analysis`）** 可用：`get_workspace`、`describe_page`、`observe_plot`、`measure`、`preview`、`commit_result`、`inspect_controls`、`operate_control`、`run_selection_edc`、`list_page_types`、`manage_view`、`create_result`、`export_1d`、`export_map`、`list_plugin_actions`、`describe_plugin_action`、`run_plugin_action`、`inspect_plugin_contracts`；用户选择一次性计算时可使用 `run_oneshot_code`；以及交互工具（`ask_user`、`present_plan`、`update_goal`、`propose_skill`）与后台任务工具（`task_status`、`task_stop`）。插件动作由实时目录决定：`list_plugin_actions` 列出内置与插件贡献的工具及其参数说明，`describe_plugin_action` 按 `tool_id` 查看声明，`run_plugin_action` 按 `tool_id` 与 `params` 调用；声明来自 `AgentToolContribution`（`op_class` 查授权矩阵）。

**插件制作（`authoring`）** 可用：`inspect_plugin_contracts`（每次调用实时解析 `bandscope/contracts/` 与槽位/锚点表，给出 2.0 契约签名、扩展点、2D/3D 交互原语与范例）、`list_projects`、`find_project`、`search_project_files`（仅内置制作模式与计划模式，按字面或可中止线性时间单行正则检索，回执上限 32 KiB，可只读检索已有参考工程而不切换写入目标）、`read_project_file`（支持省略行号整文件读取或 `start_line` / `end_line` 分段读取，单次最多 200 行、回执上限 32 KiB，整文件与分段读取采用一致的只读规则且不切换写入目标）、`edit_project_file`（仅内置制作模式普通/目标模式，对已有 UTF-8 文本文件选择 `edits` 做 1–8 处唯一精确字面替换，或用 `append_lines` 追加 1–8 行纯文本，两者不可同时使用，以整文件 `file_digest` 为 `baseline`，按 `request_id` 进程内去重）、`write_project_file`、`delete_project_file`、`diff_project`、`check_project`、`test_project`、`test_plugin_interaction`、`load_project`、`reload_project`、`rollback_project`，以及交互与任务工具。`write_project_file` 的 `content` 声明上限为 262,144 字符，但模型单次工具参数 JSON 总长（含外壳与转义）受 65,536 字符限制，超限返回 `invalid_arguments / arguments_too_long`；大文件局部修改优先走 `search_project_files` → 分段 `read_project_file` → `edit_project_file` → 回读 → `check_project`。外部 MCP 不提供 `search_project_files` 与 `edit_project_file`，其 `read_project_file` 仅保留原 `project_id` / `path` 两参数契约。写入、编辑和热加载只针对当前绑定作品，不能改主程序、安装目录或其他插件；安装、导出与选择外部文件夹只由用户点击。助手制作工程保存在 `data_root/plugin-data/builtin.agent/projects/`，分组记录为同级的 `project_groups.json`。内核插件管理页的工程保存在 `data_root/projects/`。也可在「设置 → 应用管理 → 插件管理」的「制作工程」页或「从文件夹导入」管理。

Chat Completions、Responses 与 Messages 的主请求均支持流式 SSE 与显式普通 JSON（`stream=false`），在无附图、未停止/未撤权/未切换服务模型且未进入成功响应流的前提下，对 HTTP 429/500/502/503/504 及确认发送前的连接超时/拒绝/重置按 `max_retries`（0、1 或 2，默认 2）有限重试（退避 0.5 s / 1 s + 0–0.25 s 抖动，并尊重不超过 5 s 且在剩余预算内的 `Retry-After`）；等待可被停止/关闭/撤权立即唤醒。读取超时、TLS 错误、部分响应或错误格式均禁止重发；HTTP 400/422 提示冲突能力字段但不回显原始错误正文、不自动删字段降级。图片请求支持 `tool`（DeepSeek）与 `user`（OpenAI，先补齐整批纯文本回执再追加单条临时多模态用户消息，不写回历史）两种编码，拒图或跨会话/无归属引用均禁止发送且不重试。切换服务接收方（即使地址和模型名相同）时隔离旧对话、摘要、工程代码与待发图片。每轮请求记录 `attempt_count`、`retry_wait_ms`、`last_retry_reason`、`http_status`、`response_mode`、`usage_source`（`reported` / `estimated` / `unknown`）及非敏感能力摘要，不含密钥、完整 URL、私有推理字段或原始错误响应。

`check_project` / `check_project_directory` 只做静态检查（清单、入口、路径、语法、链接、大小、依赖与 2.0 兼容性），不导入插件 Python。`test_project` / `test_plugin_interaction` 调用 `bandscope.kernel.selftest_runner.run_selftest`，在离屏子进程运行工程声明的 `tests/selftest.json` 数值自测与 `tests/ui_selftest.py` 离屏交互自测（Job Object 限额、临时副本与临时设置目录，合成数据），没有声明时如实报告 `not_run` 并列出已完成检查，隔离不可用时不降级。插件卡的测试状态绑定当前工程内容 SHA-256，内容改变后旧结果作废。`load_project` / `reload_project` 走 `bandscope.kernel.trial.TrialManager` 的窗口内试用：每个插件 ID 同时只挂一个实例，同 ID 已安装插件被临时替换，结束试用或关闭窗口恢复；加载失败自动回滚上一份成功副本。详见[插件开发](plugins.md)。

### 卡片与内置 Skill

对话卡片包括：**问题卡**（`question`，1–3 个问题，2–4 个有差别的选项，可自由填写）、**计划卡**（`plan`，内置「计划模式」下先提交计划，当前版本批准一次即可直接执行）、**目标进度卡**（`goal`，内置「目标模式」展示模型报告的条件状态、结论与工具实际产物，宿主不做强制证据拦截或续跑）、**权限确认卡**（`permission`，按授权矩阵需要询问或强制确认的操作）、**选择卡**（`choice`，功能缺口或路径选择）、**插件卡**（`plugin`，热加载/测试状态、安装/更新/导出与回滚等用户操作）、**Skill 预览卡**（`skill_preview`，模型只能提议，用户编辑并点击保存才写入）。对话中的卡片按同一 id 原位更新，历史保留可回看。

选择「执行计划」后，助手在原回合退出只读规划阶段并切换为执行工具集（移除 `present_plan`）。选择「转为目标执行」则进入目标模式。两者都会保留已确认的选择，按当前工作模式和模型能力刷新工具与提示词，后续是否调用工具或何时结束由模型自行决定，各项宿主操作授权仍然有效。

只有用户明确要求把已验证流程保存为 Skill 时，模型才用 `propose_skill` 提出预览。普通 Skill 写入 `data_root/agent/skills/<id>/SKILL.md`。改名保留内部 ID，写入使用同目录临时文件和原子替换，损坏项单独提示并保留原件。测试中设置 `BANDSCOPE_AGENT_HOME` 会优先使用该位置下的 `skills/`。Skill 不保存数据源或页面 ID、实验数据、绝对路径、密钥或历史授权。Skill 只作为任务说明，不能执行附带脚本或提升权限。两种工作模式与内置计划、目标模式可叠加使用，内置计划模式把可用工具收紧为只读集合。

### 会话、导出与一次性计算

切换会话时，窗口复用当前视图和最近两个非当前视图。回到已缓存的会话会保留滚动位置和折叠状态，并补上后台新增的消息。会话列表只重新读取有变化且尚未载入的文件。思考过程和工具详情在展开时排版，长思考按段折叠。关闭工具侧栏后，后续工具调用只更新计数和对话记录。

插件制作期间，等待回答、等待授权、确认计划、暂停及待恢复时，插件卡的安装等操作保持禁用。目标卡验收通过只表示相应条件已满足，当前回合仍可能提出新问题。制作任务结束后才允许操作插件卡。

重启后，属于当前任务且仍待回答的最后一张提问卡可直接作答。提交后先保存决定，再核对模型服务、授权、工程与数据差异。遇到差异时需先处理核对卡。旧授权和中断前未执行的工具调用不会随提问卡恢复。

同一服务配置和规范化接口地址下更换模型，沿用当前会话历史。正常完成时，任务状态与最后一轮消息一起保存。连接中断后，可输入「继续」或在重启后点击「继续」恢复原任务，宿主会重新核对数据、授权与产物。问题卡的已选内容和补充文字计入任务决策。主动停止的任务不会自动恢复。

切换服务时，可见对话共用一条时间线，各服务的模型历史、任务、工程与目标绑定在本地分开保存。切回曾使用的服务可恢复它自己的上下文。向没有对应历史的新服务发送「继续」或跨服务恢复未完成任务时，助手显示可编辑的交接摘要。请检查目标、近期要求、已确认决定和工程名，点击「发送摘要」后才会作为新消息提交。取消保留原任务。旧授权、未决批准、旧对话和工具回执不会作为交接内容自动发送。摘要会遮盖可识别的路径、邮箱和密钥，仍需检查自由文本中的敏感信息。

确认切换会撤回这个会话原来的来源勾选、临时结果访问和配对授权，切回时也要重新选择来源。取消交接不会清空原有选择。同时打开的其他会话保留各自的权限。

旧版记录缺少接收方标识时不自动重放来源不明的历史。其他服务的本地恢复缓存不写入诊断导出。会话超过 16 MiB 读取限制时，保存会优先从磁盘副本中移除最早搁置的服务缓存，保留当前服务和可见时间线。如果仍超出限制或写盘失败，保留上一个可读文件并在对话框中显示未保存提示。关闭前应先导出会话。

### 会话目录不可写时

安装版在「设置 → 应用管理 → 存储管理」显示当前用户数据目录 `data_root`。新装默认是可执行文件旁的 `UserData`。变更整个目录请使用[存储管理](../user-guide.md#存储管理)，完成迁移后再核对会话、制作工程、Skill 和分组。旧版独有的 `agent/sessions/` 留在原位置供核对，不自动合并进当前会话列表。

Agent 启动时用两个临时文件验证创建、替换和回读，随后清理。主目录拒写时，先检查同一插件数据目录下的 `sessions-recovery/`。检查通过后新会话使用该目录，窗口显示保存位置。下次启动仍能读到这些会话。已保存的会话继续写回原位置，避免生成两份进度不同的记录。

1. 如果仍有未保存提示，先保留窗口。文件占用解除或释放磁盘空间后点「重试保存」。这只保存当前对话，原来的操作不会自动执行。无需将日常启动方式改成管理员模式。
2. 从未保存成功的会话可以点「另选目录…」，选择个人可写文件夹。验证和保存都成功后，本次运行的当前会话及后续新会话写入所选位置下的 `BandScope-Recovery/plugin-data/builtin.agent/sessions/`。请保管好该目录，它包含完整会话。其他插件的保存位置不变。
3. 重启后，可在相同提示下重新选择同一文件夹。另选的恢复目录由用户保管，普通迁移只处理当前数据目录内的会话和备用会话。也可用 `--data-root "D:\个人目录\BandScope-Recovery"` 单独打开恢复目录，路径换成实际位置。该参数同时指定本次运行的插件设置、工程等数据位置，不迁移原目录，也不更改安装版保存的位置。
4. 如果已保存的会话暂时无法更新，请在关闭前右键「导出…」保留诊断包。必要时先新建会话再选择备用目录。诊断包经过脱敏，不能用来直接还原运行中的对话。

保存写入意图失败的工具回执为 `intent_persist_failed`、`executed=false`。本轮后续写操作暂停，已授权的读取可继续。恢复保存后，先核对已完成的步骤，再单独发起未执行的操作。磁盘空间不足、文件占用、会话超限和序列化失败分别提示，回执中不包含原始系统路径。

### 会话文件与导出

会话和制作工程长期保留。一次性计算在缓存目录的 `tmp/bandscope-oneshot-<任务编号>/` 内暂存解释器、输入与结果，任务占用记录放在工作目录之外。进程结束且授权导出完成后释放该目录。缓存不可用时该操作返回失败，用户已选的导出位置和已写出的结果仍由用户管理。

- 会话由 `SessionStore` 以 JSON 落盘，Agent 运行时放在插件数据目录 `data_root/plugin-data/builtin.agent/sessions/`（`SessionStore` 单独使用时默认 `%LOCALAPPDATA%\BandScope\agent\sessions`，可用 `BANDSCOPE_AGENT_HOME` 覆盖）。内容是可见对话、发给模型的历史、token 与每轮元数据、可选的 `work_mode`、任务与卡片条目以及系统提示，不含密钥、数据源别名和导出目录。关闭或重启后会话保留；删除会话不删除制作工程。
- 会话右键「导出…」打开预览与确认对话框，由 `bandscope.builtin.agent.export` 生成脱敏压缩包，包含六个文件：`manifest.json`、`session.json`、`session.md`、`tools.json`、`note.txt`、`README.txt`。导出前把密钥、URL 凭据、绝对路径与邮箱替换为占位符，并省略源码、文件正文、搜索片段、差异及新旧替换文本（含序列化的工具参数与响应）；单个字符串超过 64 KB、整包超过 64 MB 的部分截断；不修改或删除原会话，不上传任何内容。开发侧可用 `python scripts/diagnostics/agent_session_report.py <压缩包>` 汇总（`--timeline` 逐条时间线，`--json` 机器可读）。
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
| `measure` | 目标 + 版本 + `operation`（`stats`/`profile`/`peaks`/`map`/`scan`）；`ranges` 指定轴区间，或 `roi_axes` + `boxes` 指定多框，`units=index`（默认）或 `physical`（仅当被筛选轴具有匹配长度、有限值与明确单位时可用）；返回摘要、`evidence`（目标/轴来源/实际范围/样本计数/图上对齐/告警）与 `result_id`。 |
| `preview` | 原目标、版本与 `result_id`；可选 `image=true` 按当前权限发送一次性 PNG；可选 `review`（`{signal_id, control: border|region|layer, control_id?, expected: higher|lower}`）执行只读候选-对照未舍入均值方向复核并返回 `review_id`、`delta_mean`、`status`（`supports`/`contradicts`/`inconclusive`）及 `reasons`。 |
| `commit_result` | 预览引用 + `artifact`、判据 `criterion` 与 `request_id`，可选 `review_id`；直接数值提交标注 `numeric_only`，带支持复核提交标注 `supported_numeric_check`，存在未解决分歧或非支持复核结论时仍允许直接写入并在元数据标注 `numeric_only_with_unresolved_dispute`、`review` 与 `unresolved_dispute` 供参考。 |
| `observe_plot` | 目标 + 版本；三维主页可指定 `plane` 与绝对索引；可对上次图像 `image_id`/`panel`/`region` 复看（`zoom=true`）。 |
| `manage_view` | 目标 + `request_id` + `action`。支持 `new`、`new_blank`（空视图槽）、`duplicate`、`open`、`activate_page`/`activate_view`、`bind`、`switch_source`、`close`、`swap`、`zoom`、`unzoom`、`rename`、`delete_page`、`refresh`。资源不足会返回 `view_limit`，检查 `page_registered` 以免重复创建。内置助手可用 `get_workspace.task_copy_ids` 核对本任务通过 `duplicate` 生成的可见副本。副本的去噪参数独立，同源定标仍然共享。任务期间其他会话关闭最后一个视图的页面列入 `closed_during_task`。核对名称直接用 `describe_page`，需要重开时请用户确认。 |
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

### 按扫描坐标分析峰位

先用 `describe_page` 核对来源、页、修订、轴和单位。要跟踪一条扫描轴上的峰位，用 `measure` 的 `operation="scan_peaks"`，按 `regions` 指定各区的 ID 和坐标范围，按 `axis` 和 `ranges` 指定谱轴与窗口。使用 `units="physical"` 时范围按实际坐标填写。工具从未应用源变换的原始数据读取，按每个谱点参与均值的有效样本数归一。平谱、缺测和并列最强峰各有状态，不能当成确定的单峰。

双区比较可指定 `difference` 的 `left`、`right`、`baseline_before` 和 `unit`。先相减，再扣除基准范围内有效差值的均值。对照 `measured.rows`、`baseline` 和 `evidence`。核对后，用同一来源、页和修订调用 `commit_result`，传 `result_id`、`artifact="scan_curve"`、判据 `criterion` 及新的 `request_id`。按 `result_page_id` 重新描述结果页。横轴保留实际扫描坐标，缺测处断线，来源记录包含取样和峰位判据。详见[完整离线用例](../../tests/integration/test_science_challenge.py)。

单区峰位漂移可用 `scan_peaks` 的 `drift`。重复延迟先合并有效峰位，再用 `baseline_before` 之前的有效点按 `statistic` 取均值或中位数。横轴与能量单位分别由 `time_unit` 和 `unit` 指定。原始峰位索引保留在 `peak_indices`，标定不可靠时使用索引，不将它当成能量。各区域合计不超过 32 个延迟点时，可在工具记录中点“查看峰位漂移表”，对应回执的 `drift_table`。表内列出实际采样的延迟和有效帧数占采集帧数的比例。没有对应时间行表示未采样，零有效帧表示采过但没有可用的峰位。原始 JSON 保留逐帧状态，便于核对缺测、平谱和并列峰等情形。

按扫描帧求累计强度对应的能量时，选择 `operation="scan_quantile"`。每个区域用 `ranges` 和 `background` 分别指定信号框与等采样面积背景框。在每个能层上积分后扣除背景，负值截零，按能量升序累加，返回累计比例首次达到 `quantile` 的能量。全零和缺测按空值处理。可用 `frame_range` 指定从 0 开始的帧索引闭区间。用 `scan_curve` 登记后，可以把共用相同横轴的比较曲线保存到一张 CSV 中。横轴不同的曲线分别保存各自坐标，不强制插值。

同页多条 `scan` 或多条同轴 `profile` 可以直接合图。用 `create_result` 登记 `builtin:generic_curves`，以测量页为 `parent_page_id`，每条 `params.curves.series` 只传 `result_id` 和可选的 `label`。宿主核对授权、会话、来源页、修订和数据代次，从原测量读取各条曲线的坐标与数值。若回执含 `expired_result_ids`，这次没有登记页面。按原区域重测失效项，保留 `valid_result_ids` 中的引用，换新 `request_id` 后再提交整组。独立曲线仍可手填坐标，同组不能混用两种输入。

### 配对、写入和重试

启用桥接后，在本机确认客户端、会话、授权档位、来源、目标页、工程和目录。外部连接不能借用其他会话的授权。允许连接不代表允许发图。每次发图另行确认。收到目录变更或重连后重新获取 `tools/list`，使用该连接列出的名称。支持新命名规则的客户端可能看到编码后的别名，包装调用仍使用贡献的原始 `tool_id`。

每次独立写入使用新的业务编号。包装调用在 `request_id` 中传入，直接调用插件动作可用 `tools/call` 的 `params._meta["bandscope/request_id"]`。JSON-RPC 的消息 ID 仅匹配请求与响应。在同一有效授权和运行实例下，支持去重的写入可复用相同编号、相同参数的成功回执。相同编号换参会被拒绝。断线、超时或撤权后若收到 `write_unknown`，先查操作记录和实际产物。不要自动重发或换编号再写。部分完成时只核销已经写出的文件。

外部客户端修改或删除已存在的工程文件之前，必须在同一已授权连接中完整读取该文件并保留基线。截断内容不能用于整写。外部不提供局部编辑或工程搜索。参数错误可从 JSON-RPC `-32602` 的 `error.data` 查看具体字段和原因。

## 开发与测试

Agent 2.0 的自动化测试位于：

- `tests/builtin/test_agent_support.py`、`test_agent_sessions.py`、`test_agent_plugin.py`、`test_agent_parity.py`、`test_agent_parity2.py`、`test_agent_authorization.py`、`test_agent_authoring_e2e.py`、`test_agent_model_capabilities.py`、`test_agent_chat_completions.py`、`test_agent_coordination.py`、`test_agent_read_batches.py`、`test_agent_requirements.py`；
- `tests/kernel/test_selftest_runner.py`、`test_policy.py`、`test_packaging_trust.py`、`test_projects_trial.py`（离屏自测、授权矩阵、打包信任与工程试用）；
- `tests/plugins/test_official_plugin_selftests.py`、`tests/plugins/test_official_plugins_integration.py`（官方插件自测与集成）。

运行方式与离屏规则见[开发与测试](testing.md)。独立三维场景的 Windows 原生窗口验收使用 `python -m scripts.validation.verify_agent_scene3d --params <导出的场景.json> --out <新输出目录>`。将 `--params <文件>` 换成 `--live` 会使用已保存的官方 deepseek-flash 配置发送城堡请求，产生 API 用量。两种路径均使用隔离工作区，检查原生首帧、相机动作、PNG、JSON 和配方恢复。旧版 `verify_agent_dialog.py`、`verify_agent_pet.py`、`verify_agent_views.py` 等依赖退役的 1.x 模块，见 [Wave 5 旧脚本清单](../handoffs/wave5-legacy-scripts.md)。

**未执行项**：真实 `deepseek-flash` 模型联调留给 Wave 6 / R11；冻结包内 Agent 窗口、真实模型对话与维护者人工视觉复核未在本文档记为已通过，由 R0 在 Merge Gate 5 按主记录验收。测试与用法中涉及的契约、服务与工具名以 `bandscope/contracts/` 和 `bandscope/builtin/agent/` 源码为准。
