# 阶段 3 交付记录：算法制作、合成试跑与真实运行

2026 年 12 月 14 日 · 已实施（源码环境）· 冻结包未验证，真实实验数据未使用 · [插件制作模式分阶段实施计划](agent-plugin-creation.md) · [阶段 2 交付记录](agent-plugin-creation-stage2.md) · [阶段 2C 交付记录](agent-plugin-creation-stage2c.md)

## 结论

阶段 3 的前提在源码环境成立：2A、2B 完成，2C 通过。本轮接入了受限进程执行器、合成测试授权、发布规则、真实运行确认和算法结果登记，并用合成数据走通了「草稿 → 静态检查 → 合成测试 → 确认真实运行 → 流程接收结果页并导出」。

- 生成代码只在受限进程里执行：宿主把源码写进工作目录，从不导入或执行它。
- 静态检查通过不再替换默认算法版本；只有合成测试也通过的修订才发布。
- 真实运行前展示修订、测试结果、计算定义、数据源、页面、坐标单位、参数和输出；确认前不读取页面数据，拒绝时无读取、无页面、无文件。
- 冻结包未验证，执行保持关闭；没有使用真实实验数据。

## 已实施

1. **受限进程执行器**（`bandscope/agent/sandbox.py`、`bandscope/app/agent_worker.py`）
   - `sandbox.py` 把解释器与 numpy、scipy 复制到一次性目录，只授予临时 AppContainer 对副本的读取和执行；在 Job Object（进程内存 512 MiB、进程数 1、期限）里启动一个子进程；关闭时删除临时配置、Job 和目录，解释器退出时也会清理。
   - `agent_worker.py` 是宿主一侧：按页面声明读取二维输入（数据、两个坐标轴、轴单位与标签），核对绑定到轴的参数单位，把源码、参数和输入写进工作目录，启动受限进程，用 `worker_output` 校验结果后读回曲线。
   - `isolation_passed()` 只认与当前平台、冻结状态、Python 版本、应用版本完全相同，且没有失败项、未证明项不超出三项非决定性观察的 verdict。
   - 失败分类：算法抛错 `algorithm_failed`；入口缺失或缺字段 `algorithm_contract`；期限到达 `algorithm_timeout`；进程崩溃 `worker_crashed`；结果文件不合声明 `worker_output_*`；输入超过 32 MiB `input_too_large`。

2. **合成测试**（工具 `test_algorithm`，需要「合成测试」授权）
   - 在受限进程里对声明的每个样本（最多 8 个）试跑，逐字段与期望值比对（`rtol=1e-6`、`atol=1e-9`，NaN 视为相等）。
   - 结果写入修订记录；失败不改状态，也不改默认版本。
   - 每次制作任务的试跑次数有预算（32 次），用完后返回 `budget_exhausted`，重新授权才重新计数。计划里的「预算」按试跑次数实现。

3. **发布规则**
   - `validate_draft` 对算法只把修订标为可用，不改默认版本；`test_algorithm` 通过且静态检查已通过的修订才成为默认版本。
   - 流程绑定一个尚未通过测试的算法修订时，运行前列为 `untested`；没有受限进程时列为 `execution_unavailable`。
   - 重复静态检查不会抹掉已记录的测试结果：修订按内容摘要寻址，同一内容的记录保留。

4. **真实运行确认**
   - 流程里的算法步骤先解析参数（未知、缺失、类型不符的参数在读取页面前拒绝），再读取页面自身的记录与数据源的轴元数据，核对绑定轴的参数单位，然后展示：修订与内容摘要、合成测试结果、数据源、页面标题与种类、两个坐标轴及单位、参数、输出、算法源码。
   - 用户确认后才读取页面数据并启动受限进程；版本、页面或参数变化都会重新确认。
   - 运行面板用带「详细信息」（源码）的确认框询问；内置助手与外部 MCP 走同一个 `session.confirm`。

5. **结果登记与流程衔接**
   - 宿主校验曲线（形状、坐标单调、有限值、点数上限）后登记插件曲线结果页，返回新页编号；流程的下一步按编号描述并导出 CSV。
   - 算法没有直接建页、选目录或写最终文件的能力；单独运行算法条目仍然拒绝。

6. **界面**
   - Agent 对话新增「允许合成测试」复选框。
   - 运行面板对算法条目的说明改为「不能单独运行，绑定进流程后由宿主确认执行」；环境没有 verdict 时另外写明执行未开放。

## 首个算法验收

- 算法：二维切片上按 y 轴窗口求和，得到沿 x 的曲线 I(x)。源码只用到 numpy。
- 合成样本覆盖：升序均匀轴、降序非均匀轴（坐标 `[1.0, 0.5]` 与 `[30, 20, 5]`）、空窗口（结果为 0）。
- 缺失值：声明的样本是 JSON，不能写 NaN；缺失值改由输入数组覆盖——`nansum` 忽略、`sum` 传播，宿主接受声明过的 NaN，并在摘要里报告有限值个数。
- 错误单位：参数绑定到 y 轴并声明 eV，而页面的 y 轴没有单位，运行在确认之前以 `unit_mismatch` 拒绝。
- 真实页面：6×7 的合成切片，结果与宿主独立计算一致；流程随后导出 CSV，数值一致。
- 先让一版出错（沿错误的轴求和），再修复为新修订：出错版本没有替换默认版本，修复版通过后成为默认版本，三个修订都保留。

## 首跑发现并修复的缺陷

这四项都是执行器第一次真正运行才暴露的，编译和静态检查都发现不了：

1. `sandbox.py` 的启动结构与 `STARTUPINFOEXW` 不一致，`CreateProcessW` 会直接失败。探针与验证脚本改为调用生产模块后，验证的才是真正执行算法的启动器。
2. `worker_output.FieldSpec` 的文档写明 `None` 表示轴长可变，实现却拒绝 `None`。
3. 子进程把没有单位的轴写成空字符串单位，而宿主把「无单位」表示为不声明，两者对不上。
4. 契约违约的退出码被同一层的异常处理吞掉，宿主只看到「算法抛错」；改为写出契约标记文件。

## 已验证

- `tests/integration/test_agent_worker.py` 11 项：真实受限进程、合成数据。覆盖页面声明输入、结果与宿主独立计算一致、各类失败的分类、缺失值往返、只有通过测试的修订才发布、样本覆盖降序轴与空窗口、单位不符在确认前拒绝、试跑预算、确认后才读取、拒绝时无读取无产物、未测试修订与无效参数在读取前被拦、流程接收结果页并导出。
- 相关模块（`tests/agent/test_flows`、`test_personal`、`test_worker_output`、`test_grants`、`test_runs`、`test_tasks`，`tests/integration/test_agent_flows`、`test_agent_worker`、`test_agent_clients`、`test_agent_reference_task`，`tests/ui/test_personal_panel`、`test_agent_flow_dialog`）共 146 项；其中 144 项同批运行时有 1 项失败（stdio 工具清单断言没有排除新工具 `test_algorithm`），修正后该模块与新增用例分别重跑通过，合计 146 项通过。
- 隔离验证改用生产启动器重跑：25 PASS、0 FAIL、3 UNPROVEN，退出码 0，写出 verdict；`isolation_passed()` 在本机返回 True。
- 全量回归按目录分段执行（阶段 3 的源码状态）：11 个目录共 3883 项全部通过。分目录计数：agent 145、core 273、exporting 401、extensions 548、integration 1086、plugins 185、processing 166、release 13、rendering 213、ui 767、updates 86。日志在 `.local/logs/agent-plugin-creation-stage3/full/`。这次回归之后，为阶段 4A 预备而改动的 `tests/integration/test_agent_worker.py` 与 `tests/agent/test_flows.py` 不在其中。

## 未验证

- 冻结包：未构建、未运行，执行保持关闭。
- 真实实验数据：未使用；`.local/data/WSe2_step.npz` 没有被读取。
- 真实窗口下的交互：测试都在离屏环境；确认框与运行面板没有在原生窗口里点过。
- 运行中的取消与进度：执行是同步的，只有期限终止；长任务的进度、取消和超时回收留给阶段 4B。
- 并发与长时间运行：每次执行复用同一个 AppContainer 与 Job，只验证了串行短任务。
- 大输入：只验证了超过 32 MiB 被拒，没有验证接近上限的输入。

## 复现

```powershell
.\.venv\Scripts\python.exe -m unittest tests.integration.test_agent_worker -v
.\.venv\Scripts\python.exe -m scripts.validation.verify_agent_isolation
```

## 下一步

- 阶段 4A：把结果扩展到曲线组与二维图（预览、登记、导出）。
- 阶段 4B：三维与四维结果另存并自动打开。
- 冻结包环境需要单独构建与验证；使用真实实验数据前需要单独确认。
