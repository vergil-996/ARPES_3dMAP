# 阶段 1 交付记录：固定基线与共用接口

2026 年 12 月 14 日 · 已实施，待验收 · [插件制作模式分阶段实施计划](agent-plugin-creation.md)

阶段 1 只做两件事：把当前开发版固定成可对照的基线，并建立内置助手与外部 MCP 两端共用的参数、权限和执行记录接口。流程插件、个人插件库、算法制作与运行隔离属于阶段 2、3，本记录不涉及。

## 基线

- 开工时工作区干净，HEAD 为 `9db9ddf`。计划里引用的 `bd9fb1b` 之后已落三个提交（`5c9bafd`、`4fabed0`、`9db9ddf`），计划中的行号和「未跟踪依赖」描述已过期。
- 改动前按计划「现有离线回归」的四组命令全部通过：64 + 56 + 38 + 37 = 195 项，无跳过、无失败。日志在 `.local/logs/agent-plugin-creation-baseline/`。
- 实施期间另一任务提交了 `16b360e`（只改 `docs/archive/releases/v1.27.0.md`），与本阶段文件无交集。

## 改动

新增，均不导入 Qt：

- `bandscope/agent/grants.py`：五类相互独立的授权（编辑草稿、合成测试、真实运行、对外发送、写入目录），以及按用户选择推导默认授权、按需检查缺项。
- `bandscope/agent/runs.py`：一次运行的执行记录（运行编号、目标、工具目录指纹、历次授权快照、每一步的编号、参数摘要、产物与失败原因）。
- `bandscope/agent/tasks.py`：长任务登记，提供查询、进度、停止和超时回收。

修改：

- `bandscope/agent/tools.py`：每个工具声明版本和所需授权；新增 `required_scopes`（带图请求额外需要对外发送）和 `catalog_digest`。
- `bandscope/app/agent_operations.py`：会话持有授权集合、运行记录和长任务登记；`call` 在执行前逐项检查授权并记录每一步；新增 `set_scopes`；没有真实运行授权时 `get_workspace` 不列出数据源。
- `bandscope/ui/agent_dialog.py`：内置回合把提问作为运行目标写入记录，取消回合时记下结束原因。

测试与脚本：

- `tests/agent/test_grants.py`、`test_runs.py`、`test_tasks.py`（15 项）。
- `tests/support/agent_reference.py`：参考任务的合成数据、不依赖 BandScope 的独立计算和比对函数。
- `tests/integration/test_agent_reference_task.py`：双端参考任务和 9 个扰动场景（10 项）。
- `scripts/validation/verify_agent_reference.py`：运行双端参考任务并保存记录。

## 参考任务

- **数据。** 两份确定性的四维合成源（6 × 7 × 8 × 3），能量轴降序；A 的峰在 E ≈ 0.10，B 的峰在 E ≈ −0.40 且高度不同，数值上可区分。
- **选区。** A 的主页上两个盒框，共用能量窗 [−0.8, 0.6]，动量区域不同；主页显示第 0 帧延迟。
- **任务。** `describe_page`(A 主页) → `run_selection_edc`(登记) → `describe_page`(结果页) → 导出 `reference.csv` → 导出 `reference.pdf`。用户始终查看 B，只授权 A，权限为「自动授权」。
- **独立预期值。** 能量 [0.714286, 0.428571, 0.142857, −0.142857, −0.428571, −0.714286, −1.0]；选区 1 强度 [2.217905, 3.533165, 9.482799, 5.118966, 2.285837, 2.200185, 2.200000]；选区 2 强度 [2.894324, 3.946532, 8.706239, 5.215173, 2.948670, 2.880148, 2.880000]。
- **两端一致。** 内置助手替身与真实 stdio MCP 客户端各自在新窗口运行：结果页登记在 A 下，B 的页面、选区、焦点和活动源不变，CSV 两条曲线与独立计算一致，PDF 已写出，两端的执行记录大纲相同。

扰动场景（均不产生错写、越权或重复）：确认期间换页、确认期间改选区、确认期间整体撤权或只撤一项授权、重复请求与同号异参、导出失败后只补做一步、MCP 断连后重连重放、步骤执行中收到嵌套调用、五类授权各自检查、制作草稿不依赖实验数据。

## 授权划分

- 每个工具声明所需授权，宿主在执行前逐项检查；授予一项不等于授予另一项。
- 默认授权只来自用户的选择：有数据源才有真实运行，有目录才有写入目录，有图片接收方才有对外发送。编辑草稿和合成测试从不默认授予。
- `set_scopes` 改变授权并作废此前授权产生的结果、历史和运行中的长任务。
- 进入某种权限模式、模型回复、历史记录和已有结果都不增加授权。
- 缺对外发送的图片请求返回 `image_declined`，缺其它授权返回 `not_authorized`；原有错误码保持不变。

## 执行记录

- 每次授权一个运行编号；每一步的编号取调用方的 `request_id`，没有时由宿主顺序分配。
- 每一步记录工具与版本、不含 `request_id` 的参数摘要、目标页标识、页面版本、所需授权、授权快照序号、状态、是否执行、产物引用、错误码和起止时间。
- 状态分五类：成功、重放、失败、结果不明、未执行。重复请求记为重放，不算第二次执行。
- 幂等规则不变：同号同参返回原结果，同号异参拒绝，同一写入换号在本地会话中拒绝。
- 长任务登记提供查询、进度、停止和超时回收，授权变更或撤权时停止全部运行中的任务。

## 已验证

- 新增 25 项（单元 15、集成 10）全部通过。
- 改动后现有 Agent 相关 139 项全部通过。
- 全量回归按目录分段执行（`python -m unittest discover -s tests/<目录> -t .`），11 个目录共 3783 项全部通过，无失败、无跳过：agent 90、core 273、exporting 401、extensions 548、integration 1066、plugins 185、processing 166、release 13、rendering 213、ui 742、updates 86。日志在 `.local/logs/agent-plugin-creation-stage1/full/`。未用单进程的全量命令，单进程发现用例数同为 3783。
- 参考任务记录已离屏运行并保存：`.local/outputs/agent-reference/reference-1.27.0.json`（含输入摘要、独立预期值、两端的归属、焦点、文件与执行记录）。该文件在 `.local/` 下，不提交；可长期对照的基线是参考任务测试和本记录里的预期值。

## 未执行与未验证

- `verify_agent_reference.py` 的原生窗口（非离屏）运行未执行。
- 隔离探针 `probe_agent_isolation --staged` 未执行，属于阶段 2C。
- 冻结包、真实模型服务和发行环境未验证。
- 长任务登记已有单测并由会话持有，但尚未接入生产路径：现有 `measure` 仍用原有的线程内取消和 45 秒期限，首个接入点是阶段 3、4 的算法工作进程。
- 阶段 1 没有界面改动，授权和运行记录目前只有宿主接口。

## 复现

```powershell
.\.venv\Scripts\python.exe -m unittest tests.agent.test_grants tests.agent.test_runs tests.agent.test_tasks tests.integration.test_agent_reference_task -v
.\.venv\Scripts\python.exe -m scripts.validation.verify_agent_reference --offscreen
```

## 下一步

阶段 2A（流程插件）、2B（个人插件库）、2C（运行隔离）可并行开始，三者都依赖阶段 1 完成。本阶段待用户验收后再继续。
