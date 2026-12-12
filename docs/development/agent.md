# Agent 与 MCP 使用说明

内置助手与外部 MCP 客户端使用同一套工具，操作本机已打开的 BandScope 窗口。可以管理视图、调整控件、创建分析页和导出一维结果。无需安装新的运行依赖。

## 使用内置助手

1. 打开一个或多个数据源，点击顶部「Agent」。窗口分三栏：左侧是会话历史（新建会话、搜索、重命名、删除），中间是对话和输入框，右侧是可折叠的工具调用历史。新建视图和切片无需预先框选。
2. 点 Agent 窗口右上角的齿轮，进入主窗口的「设置 → Agent」。在「模型服务」里添加提供商：选一个常用服务或自定义，填写名称、API 根地址和密钥，点「保存配置」。保存后自动读取该服务的模型列表。可以保存多个提供商，各自使用自己的地址、模型和密钥；对话框左下角可随时切换当前提供商。默认服务地址为 `https://api.deepseek.com`，模型为 `deepseek-flash`，思考强度为「最高」。按 [DeepSeek 服务说明](https://api-docs.deepseek.com/)和[思考模式说明](https://api-docs.deepseek.com/guides/thinking_mode/)使用 Flash 别名及 `thinking.type=enabled`、`reasoning_effort=low/high/max`。2026-12-12 核对时该别名对应 V4.1-Flash-1017，服务商日后可更新别名所指版本。
3. 点输入框左下角的「+」勾选允许访问的数据源，菜单里的「刷新列表」可查找新打开的源。要写文件时在设置里选择导出目录。
4. 在输入框下方选好提供商、模型、思考强度和权限，然后提问。Enter 发送，Shift+Enter 换行。输入框右下角显示当前上下文占用。
   - 主动询问：每一步工具操作前都在对话里给出确认卡片。
   - 自动授权：导出文件、删除页面、点工具栏、菜单或插件命令时询问，其余直接执行。
   - 始终授权：授权范围内不再询问，导出的文件直接写入所选目录。

   所有模式都禁止覆盖已有文件。工具调用在对话里显示为一行，点这一行或右上角的「工具调用」可展开右侧历史，查看每次调用的参数与返回；思考过程折叠成一行，点开可看全文；回复逐字流式显示。运行中右下角变为停止按钮，停止只影响后续步骤，已经发出的模型请求仍可能计费。单次本地计算和出图在宿主内同步完成。
5. 会话保存在本机，关闭 Agent 再打开、或者重启程序后都还在。左侧「新建会话」开始一段新对话；列表按最近更新排序，可搜索标题和内容，可重命名，可删除（不可撤销）。关闭助手会清空未保存的密钥并断开 MCP。保存的提供商配置、已创建的结果页和文件保留。数据源与导出目录授权不随会话持久化。

## 试用自己开发的插件

可在「设置 → 应用管理 → 插件管理 → 开发中」选择含 `plugin.json` 的目录。请先检查完整源码，尤其是由模型生成的代码。每次加载或重载均由用户确认，Python 代码以当前用户的权限运行。保存修改后点「重载」，关闭主窗口后该插件失效。正式安装和开发试用不能在同一窗口占用同一插件 ID。

阶段 4 提供了[可信源码热加载](plugins.md)。助手和 MCP 尚不提供自动生成、试跑或批准 Python 插件的工具。

## 可以直接尝试的指令

> 给当前页新建一个独立视图，保留原图。只把新图的色带改为 inferno，相机方位角设为 55 度、仰角设为 20 度。

> 从三维主页开一张 XZ 切片，把 Y 区间调到中央三分之一，再并排显示原图和切片。

> 从 XY 切片绘制一条经过中心的水平 E–k 路径，先核对 X 和 Y 的实际范围。

> 查一下当前页能用的去噪参数。把去噪流程设成一步高斯平滑，Kx、Ky 标准差均为 1 个采样点，能量轴不平滑。

> 查看当前页的选区，对编号 1 和 2 分别提取 EDC。只报告曲线点数、能量范围与单位，不创建结果页。

再请求保存。

> 对第一个数据源的主页使用全部选区创建一张 EDC 结果页，导出 sample.csv 和 sample.pdf。保持我现在的视图。

多选区 EDC 使用相同能量轴时，CSV 第一列为 E，后面各列按结果中的曲线顺序排列。能量轴为索引时不要将数值当作 eV。若选区、定标或数据处理状态改变，先检查新范围再重试。

### 数据和密钥

每个 Windows 用户在本机保存多个提供商。BandScope 将每个提供商的名称、API 地址、模型和密钥写入 [Windows 凭据管理器](https://learn.microsoft.com/en-us/windows/win32/api/wincred/ns-wincred-credentialw)的一条通用凭据 `BandScope/Agent/ModelAPI/v2/<编号>`，顺序和当前提供商记在 `BandScope/Agent/ModelAPI/v2/index`，都不会写入普通应用设置。保存后密钥框只显示提示，发送时按当前提供商重新读取。请勿与不受信任的人共用 Windows 账户。

- 旧版本保存的单条配置 `BandScope/Agent/ModelAPI/v1` 在第一次打开时自动迁移为第一个提供商，迁移成功后旧凭据删除。
- 更换密钥时在设置里输入新值并点「保存配置」，可留空密钥框沿用该提供商已保存的密钥。在对话框里切换模型会同步更新当前提供商的配置。
- 修改 API 地址后保存必须重新填写密钥，旧密钥不会跟着地址走。本机地址（localhost）可以不填密钥。
- 在列表里选中提供商点「删除」并确认，可从本机移除该凭据。要使密钥在其他设备也失效，请在服务商处撤销。
- 如果系统凭据存储不可用，助手会提示保存失败。这次会话仍可使用刚填写但未保存的服务，关闭 Agent 后失效。

模型会收到提问、必要的对话上下文及工具返回的来源标识、轴范围、选区编号、结果摘要或导出文件名。工具不回传原始体数据、逐点数组、图片、用户源别名或绝对路径。请避免把敏感内容写入提问或导出文件名。勾选「仅问答」可关闭工作区工具。模型返回的解释应结合本机曲线核对。

可改为兼容 Chat Completions 的外部 HTTPS 或本机 HTTP 服务，填写根地址，程序追加 `/chat/completions`，模型列表取自 `<根地址>/models`，服务不提供列表时手动输入模型名。请求使用流式输出并带 `stream_options.include_usage`，服务需兼容这两项。修改地址后需重新填写密钥。DeepSeek 的思考强度仅用于其官方服务，其他服务下该选项不可用。其他服务不支持工具时请在「授权与限制」里勾选「仅问答」。

「授权与限制」里的三项上限（都保存在应用设置里）：

| 设置 | 默认 | 范围 | 说明 |
|---|---|---|---|
| 上下文长度 | 1,000,000 tokens | 8,000 – 10,000,000 | 一次请求能带的对话长度 |
| 单轮请求上限 | 不限 | 0 – 500 次，0 为不限 | 一次提问里最多向模型发几次请求 |
| 单会话最大 token | 不限 | 0 – 100,000,000，0 为不限 | 整个会话累计用量达到后停止 |

单轮请求上限和单会话最大 token 默认不限，与主流 coding agent 的默认设置相同。上下文长度按服务报告的用量估算，占用超过 80% 时自动压缩：较早的消息由模型压成一段摘要，摘要失败时直接省略并注明条数；当前提问和最近的消息保留，工具调用与其结果不会被拆开。单次回复最多 8192 tokens，单次请求超时 90 秒，每轮最多 5 分钟。

### 会话历史

会话保存在 `%LOCALAPPDATA%\BandScope\agent\sessions`，每个会话一个 JSON 文件，内容是可见的对话记录、发给模型的历史消息和 token 计数，不含密钥、数据源别名和导出目录。删除会话即删除对应文件。上下文压缩只影响发给模型的历史，界面里的对话记录不会被改写。

## 视图与控件的边界

- 同一页面最多占用一格。“新建视图”复制来源页的参数和选区，原图与副本可分别调色和旋转。“打开已有页面”会复用已有格。最多同时显示六格，关闭一格仍保留页面。删除页面会连同子页删除，需要单独确认，助手不能删除数据源主页。
- 常用科学控件直接按值操作，优先查当前范围、单位和可用选项。绘制比例作用于整个数据源。相机角度与数据旋转是两个不同参数。跨源操控界面要先切换到已授权来源。后台 EDC 和一维导出可保持原焦点。
- 界面工具可读取当前分析面板、画布工具条、时间条、部分浮窗和标定对话框的控件类型、按钮标签及数值。普通点击会排队，仍需再次查询状态。工具栏、菜单、参数对话框和已注册插件分析命令有确认步骤。插件由本机已安装的代码执行。
- 助手看不到 API 密钥输入框、授权确认框和系统文件选择器。打开文件、选择路径及全局设置中的操作由用户完成。画布可接收相对坐标手势，工具无法直接观察屏幕像素。尚未对所有自绘控件、插件弹窗和手势逐一验收。

## 连接外部 MCP 客户端

此方式由外部客户端自行配置模型，BandScope 侧无需填写模型密钥。

1. 在目标窗口打开 Agent，用输入框左下角的「+」勾选来源，在对话框里选权限，在「设置 → Agent → 授权与限制」里选好目录。
2. 到「设置 → Agent → 外部 MCP」点击「启用连接」。把临时配置中的 `command` 和 `args` 原样填入客户端的 stdio 服务设置。支持 `mcpServers` 格式的客户端可直接采用复制的配置。外部客户端的工具调用记录显示在 Agent 窗口右侧。
3. 确认发起连接的是自己启动的客户端，核对授权来源和目录后批准。客户端名称由对方提供。客户端可将摘要转发到它配置的服务。
4. 每个窗口单独启用，一次只连接一个客户端。客户端断线后仍需在窗口内重新批准。点击「撤销连接」、改变授权设置或关闭助手后，旧配置失效。重新启用时要更新客户端配置。

源码模式调用当前 Python 和 `start.py --agent-mcp`，冻结版调用 `BandScope.exe --agent-mcp`，后接窗口生成的一次性会话名称。配置中不包含模型密钥。外部通信使用 stdio，本机进程间使用 Qt 本地连接，不监听 TCP 端口。

| 工具 | 用法 |
|---|---|
| `get_workspace` | 空对象。返回授权数据源、页面 ID、页型、焦点和能否导出。 |
| `describe_page` | 传 `source_id` 和 `page_id`，取得 `revision`、轴标签、范围、选区编号和可用动作。 |
| `manage_view` | 传目标和 `request_id`。`action` 支持 `new/open/activate/switch_source/close/swap/zoom/unzoom/rename/delete_page/refresh`。交换时提供 `other_page_id`，改名时提供 `title`。 |
| `create_result` | 在当前焦点页指定 `action`，支持 `slice_xy/slice_xz/slice_yz/energy_dos/slice_dos/second_derivative/log/copy_curve/paste_curve`。三维二阶导用 `axis` 指定 X、Y 或 E，默认 E。 |
| `inspect_controls` | 传焦点页目标，`section` 可选 `main`、`widgets`、`canvas` 或 `denoise`。返回控件 ID、现值及适用参数，`search` 可过滤。 |
| `operate_control` | 传目标、`request_id`、`control_id` 和字符串 `value`。参数可为选项名、数字、布尔值、`click` 或 JSON 字符串。用 `selection` 新建或更新框，按 `limits` 所列轴序交替传入上下界。 |
| `run_selection_edc` | 传上述目标、版本及 `request_id`。可传字符串数组 `selection_ids`，缺省使用全部选区。默认试算，`register=true` 时返回 `result_page_id`。 |
| `export_1d` | 先查询结果页版本，再传该页目标、版本、`request_id`、`kind`、`fmt` 和带扩展名的 `filename`。允许 `data/csv` 或 `figure/pdf`，只接受简短文件名。 |

不同写入使用不同的 `request_id`。同一授权下重试相同参数复用成功结果。相同 ID 配不同参数会被拒绝。外部客户端重新配对或重启前请先核对已生成的页面和文件。

## 开发联调

离线测试见[开发与测试](testing.md)。以下命令只用临时合成数据。验证脚本保留真实加载、控件和结果工作区，替换 GPU 绘制和更新检查。`--live` 通过不回显的终端提示读取密钥，会产生真实服务用量，请勿把密钥写在命令行。MCP 客户端使用独立测试环境，SDK 不进入应用依赖。

```powershell
python -m scripts.validation.verify_agent --live
python -m scripts.validation.verify_agent --live-views
python -m venv .local/agent-client
.local/agent-client/Scripts/python.exe -m pip install "mcp>=1.15,<2"
python -m scripts.validation.verify_agent --mcp-python .local/agent-client/Scripts/python.exe
python -m scripts.validation.verify_agent --mcp-python .local/agent-client/Scripts/python.exe --bridge-exe .local/agent-dist/BandScope/BandScope.exe
```

最后一条命令验证冻结版 stdio 适配进程连接源码测试窗口。完整安装器和人工视觉复核需单独记录。

`python -m scripts.validation.verify_agent_dialog` 会离屏生成各状态的截图（未配置提示、空对话、对话与右侧工具历史、授权确认、数据源菜单、会话列表、总设置窗口的 Agent 页），保存在 `.local/outputs/agent-dialog/`。离屏模式在本机不加载系统字体，需先设置 `QT_QPA_FONTDIR=C:\Windows\Fonts`，否则截图里没有文字。

另外，运行 `python -m scripts.validation.verify_agent_views` 可打开原生 Qt 和 VTK 窗口，以本机 `.local/data/WSe2_step.npz` 检查视图和框选。截图保存在 `.local/outputs/agent-views/three-views.png`。这项检查只调用本地工具，不连接外部模型。
