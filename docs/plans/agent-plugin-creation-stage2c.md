# 阶段 2C 交付记录：独立验证 Windows 运行隔离

2026 年 12 月 14 日 · 已实施，**源码环境通过**（网络限制已证明），冻结包未验证 · [插件制作模式分阶段实施计划](agent-plugin-creation.md) · [隔离边界](../architecture/agent-integration.md#代码试跑的边界) · [既有判定](agent-scientific-analysis.md#windows-隔离判定)

本记录只回答一个问题：这台机器的源码环境能否安全试跑生成的 Python。答案是：源码环境可以，冻结包还不能。文件、凭据、子进程、资源与输出校验都有逐项证据；网络一项最初只有超时，后来补了能给出明确结论的检查，现已证明受限。

## 目标

- 用仓库固定探针复核数值依赖与资源限制，不改动它的判据。
- 另写脚本，对同一固定合成输入逐项记录授权外文件、子进程、环境变量、Windows 凭据管理器、网络、取消、超时、内存超限、崩溃、缺失成功标记与临时资源回收，并给出宿主侧正向对照。
- 宿主只接收声明过的数值数组：输出检查器拒收可执行对象、非数值 dtype、错误形状、非有限值、错误单位与超体积文件。
- 源码版与打包版分别判定；任何一项不能验证都如实标为未证明，不用更弱的替代冒充。

## 固定探针

```powershell
.\.venv\Scripts\python.exe -m scripts.validation.probe_agent_isolation --staged
```

原始输出，退出码 1：

```json
{"model_execution": "disabled", "platform": "win32", "staged": true, "numeric": 73, "timeout": "terminated", "memory": 73, "malformed": 0, "crash": 45, "loopback": 19}
```

| 键 | 值 | 含义 |
| --- | --- | --- |
| `numeric` | 73 | NumPy/SciPy 固定计算成功；只有授权外文件读取、子进程创建、合成密钥三项都被拒之后才返回 73 |
| `timeout` | "terminated" | 2 秒期限到达后由 Job Object 终止 |
| `memory` | 73 | 768 MiB 申请触发 MemoryError（进程内存上限 512 MiB） |
| `malformed` | 0 | 正常退出且没有成功标记，宿主不得视为成功 |
| `crash` | 45 | `os._exit(45)` 被识别为异常退出 |
| `loopback` | 19 | 2 秒内未连上 127.0.0.1，返回超时码 19；探针要求 73 |

探针的判据没有改动。它对回环只认「明确的权限拒绝」，而本机回环连接得到的是超时，所以探针自身仍返回 1。回环是否受限改由下面的 UDP 检查回答：宿主监听端口收得到自己的数据报，收不到受限进程发出的数据报。去掉 `--staged` 时同一命令输出 `{"model_execution": "disabled", "platform": "win32", "staged": false, "numeric": 106}`，退出码 1：直接使用开发解释器无法受限启动，必须复制运行时并只授予副本权限。

## 独立验证

```powershell
.\.venv\Scripts\python.exe -m scripts.validation.verify_agent_isolation
```

28 项：25 PASS、0 FAIL、3 UNPROVEN，退出码 0。脚本串行启动受限进程，报告写入 `.local/outputs/agent-isolation/isolation-1.27.0.json`。

### 宿主正向对照

| 项目 | 状态 | 观测 |
| --- | --- | --- |
| 宿主读取合成哨兵 | PASS | 读到合成内容；与受限进程的 PermissionError 构成对照 |
| 宿主连接回环监听 | PASS | 连上 `127.0.0.1` 动态端口 |
| 宿主写入并读回合成凭据 | PASS | `CredWriteW` 写入随机后缀名称的通用凭据，`CredReadW` 读回同一内容 |
| 受限进程写入工作目录 | PASS | 子进程能在获授权目录写出文件，因此后续结果文件缺失只能归因于子进程未写，而非写入被整体禁止 |

### 受限进程

| 项目 | 状态 | 观测 |
| --- | --- | --- |
| 授权外文件读取 | PASS | 哨兵文件在未授权目录内，`open` 抛 PermissionError，子进程退出 73 |
| 子进程创建 | PASS | `subprocess.run` 抛 OSError，winerror 1816（配额不足），退出 73 |
| 合成密钥环境变量 | PASS | 受限进程只收到白名单环境变量，`BANDSCOPE_SYNTHETIC_SECRET` 不存在 |
| 凭据管理器读取 | PASS | `CredReadW` 失败，winerror 5（拒绝访问），退出 74；同一凭据宿主读得到 |

### 网络

最初四项都判为未证明：回环只有超时，非回环地址无人监听时宿主与受限进程都得到 10061，绑定成功，DNS 仅记录。按计划，超时不能当作限制的证据。之后补了三类检查，结论如下。

| 项目 | 状态 | 观测 |
| --- | --- | --- |
| 远端 TCP 出站 | PASS | 连向保留地址 `192.0.2.1:9`（RFC 5737，路由可达、不是任何真实服务）被直接拒绝，winerror 10013（WSAEACCES） |
| 远端 UDP 出站 | PASS | 受限进程发 300 个 1000 字节数据报到同一地址，网卡发送计数增长 0 字节；宿主同样一批增长 312,600 字节 |
| 回环 UDP | PASS | 宿主监听端口收到自己的数据报，收不到受限进程发出的 |
| 本机非回环地址 UDP | PASS | 同上，地址为 `10.7.2.12` |
| 本机非回环地址 TCP（宿主在监听） | PASS | 宿主连得上监听端口；受限进程连同一端口超时，连接未建立 |
| 回环 TCP | UNPROVEN | 宿主连得上，受限进程超时；只有超时，不单独作为证据 |
| 监听绑定 | UNPROVEN | 受限进程绑定回环端口成功；绑定本身不是拒绝信号 |
| DNS | UNPROVEN | `localhost` 解析为 127.0.0.1 与 ::1（hosts 文件）；`.invalid` 返回 11001。仅记录 |

三项决定性证据是：远端 TCP 被明确拒绝、远端 UDP 没有任何字节离开本机、回环 UDP 未送达。回环与本机地址的 TCP 超时与之一致，只作旁证。

### 取消、异常与资源

| 项目 | 状态 | 观测 |
| --- | --- | --- |
| 计算途中取消 | PASS | 宿主在子进程计算 1.2 秒后调用 TerminateJobObject；退出码 50，`.done` 标记未写出，进程已不存在，Job 内活动进程为 0 |
| 超时 | PASS | 2 秒期限到，状态 terminated，退出码 50 |
| 内存超限 | PASS | 768 MiB 申请触发 MemoryError，退出 73 |
| 崩溃 | PASS | `os._exit(45)` 被识别为 45 |
| 缺失成功标记 | PASS | 正常退出 0 但没有结果文件，宿主不判成功 |
| 临时资源回收 | PASS | 临时目录已删除；`%LOCALAPPDATA%\Packages\<name>` 与 `HKCU\...\AppContainer\Storage\<name>` 在关闭前存在、关闭后消失；Job 句柄关闭后 `GetHandleInformation` 返回 ERROR_INVALID_HANDLE(6) |

## 宿主输出检查

`bandscope/agent/worker_output.py`（纯标准库加 numpy，不导入 Qt）是工作进程结果文件进入宿主的唯一通道。契约写在模块 docstring：单个 NPZ，每个字段一个同名成员，可选 `__meta__` 声明单位；调用方用 `ResultSpec`/ `FieldSpec` 声明字段、形状、dtype、单位、坐标轴与是否允许 NaN；读取一律 `allow_pickle=False`，先解析 `.npy` 头再决定是否加载；磁盘大小与解压后总大小都受 `max_bytes` 限制。通过时返回可 JSON 序列化的摘要，失败时抛 `bandscope.agent.tools.Rejected`，错误码稳定、details 只含字段名与数值上限，不含路径、数组内容或异常文本。

受限子进程写出的文件与宿主判定：

| 子进程写出 | 宿主结果 |
| --- | --- |
| `valid.npz`：3 点 E/I，声明单位 | 接受；934 字节，两个 float64 字段，E 递增、范围 [−1, 1]，有限值 3/3 |
| `corrupt.npz`：非归档字节 | `worker_output_unreadable` |
| `shape.npz`：I 只有 2 点 | `worker_output_bad_shape` |
| `object.npz`：object dtype（pickle 载荷） | `worker_output_executable_payload` |
| `oversize.npz`：I 40 万点、约 3.2 MB | `worker_output_too_large` |

单测 `tests/agent/test_worker_output.py` 30 项全部通过。

## 复验：改用生产启动器（阶段 3 接入后）

阶段 3 把启动逻辑收进 `bandscope/agent/sandbox.py`，固定探针与本脚本改为直接调用它，不再各自维护一份 ctypes 结构。原因是接入前两份实现已经漂移：生产模块的启动结构只声明了 3 个 DWORD（正确的是 8 个 DWORD 加 2 个 WORD），属性表指针还放在了三个标准句柄之前，`CreateProcessW` 会直接失败；而当时验证通过的是脚本里的另一份代码。

重跑同一命令，28 项结果不变：25 PASS、0 FAIL、3 UNPROVEN，退出码 0。固定探针的输出也与上表一致（`loopback` 仍为 19，探针自身退出码仍为 1）。两处变化如实记录：

- 远端 UDP 一项，宿主对照批次上线路 313,131 字节，受限批次 814 字节（判定阈值是宿主批次的十分之一）。此前一次受限批次为 0 字节；814 字节远小于 300 个 1000 字节数据报，只能是测量窗口内的其他流量。
- 通过时写出 verdict 文件 `%LOCALAPPDATA%\BandScope\isolation\verdict.json`。应用只在平台、冻结状态、Python 版本、应用版本完全相同，且 `failed` 为空、`unproven` 不超出三项非决定性观察时，才开放生成代码的执行；任何新的未证明项都会让 verdict 不成立。

## 结论

**源码环境：隔离边界已证明，可以开放生成代码的试跑与真实运行。** 已证明：授权外文件读取、子进程创建、合成密钥环境变量、Windows 凭据读取被拒；远端 TCP 出站被明确拒绝，远端 UDP 没有任何字节离开本机，回环与本机地址的 UDP 未送达；取消、超时、内存超限、崩溃与缺失成功标记都能被识别；损坏、错误形状、可执行对象与超体积结果被宿主拒收；临时目录、AppContainer 配置与 Job 句柄均已回收。仅记录、不作证据的三项：回环 TCP 超时、绑定成功、DNS 解析结果。

**打包/冻结环境：未验证，保持关闭。** 本次没有构建或运行冻结包，源码版结论不能外推。

## 复现

```powershell
.\.venv\Scripts\python.exe -m unittest tests.agent.test_worker_output -v
.\.venv\Scripts\python.exe -m scripts.validation.probe_agent_isolation --staged
.\.venv\Scripts\python.exe -m scripts.validation.verify_agent_isolation
```

## 未执行与未验证

- 外网访问与任何外部服务：未执行。远端探测的目标是 RFC 5737 保留地址，被拒绝的连接没有发出任何数据包；UDP 批量发送若未被拦截会经网关发出，计数显示为 0。
- 真实凭据与用户配置：只写入随机后缀的合成通用凭据，用完即删；未读取任何已有凭据。
- 冻结包：未构建、未运行，冻结环境的文件、网络与资源限制全部未验证。
- 非 Windows 平台：脚本只在 win32 运行。
- 入站连接：没有远端对端，未验证外部主机主动连入受限进程的情形。
- 取消链路：只在验证脚本内终止 Job Object；界面与宿主的取消请求如何接到工作进程属于阶段 3。
- 并发：脚本串行复用同一个 AppContainer 与 Job，未验证多任务并发、长时间运行或大输入下的行为。
- 文件范围：只验证了一个未授权目录内的合成哨兵；未做全盘遍历、符号链接或重解析点检查。
- 数值语义：坐标角色、单位换算、物理量含义与有效值策略属阶段 3、4；本记录只覆盖「是否符合声明」。

## 实现要点

- AppContainer 令牌是低完整性，工作目录必须先 `icacls /setintegritylevel (OI)(CI)L`；否则强制完整性控制的 no-write-up 会先于 DACL 拒绝写入。
- 子进程创建被拒的确切错误是 winerror 1816；凭据读取被拒是 winerror 5，不是「找不到」。
- `DeleteAppContainerProfile` 幂等，二次删除仍返回 0，不能作为删除证据；改用 Packages 目录与 AppContainer 存储注册表键是否消失。
- 本机自己的地址走本地协议栈：受限进程连无人监听的端口会收到 10061，连有监听的端口则超时。只有指向远端地址的连接才会得到明确的 10013。
- UDP 的 `sendto` 在被过滤时仍然返回成功，是否发出要看网卡发送字节计数。
- 结果文件在工作目录内由低完整性进程写出，宿主仍可读取；宿主检查必须在读入后才信任内容。
