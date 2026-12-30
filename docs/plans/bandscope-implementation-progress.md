# BandScope 本地实施主记录

**2026-12-26 · 阶段 0–6 获批范围已实施，本地自动验收通过。** 本地源码版本 2.3.0。未提交、未推送、未创建标签、未发布。对外验收从本页最后一节接续。

本轮按[总计划](bandscope-implementation.md)、[契约与八类能力](bandscope-implementation-contracts.md)、[任务和验收矩阵](bandscope-implementation-stages.md)连续执行 0–6。三份定稿保留规划时的表述。本页是唯一进度记录，每个编号采用矩阵同号条目的全部正反判据。目标为代码、文档和本地自动验收，未授权推送与发布。原生视觉、真实模型、外部客户端、额外硬件和正式发行另验。

## 基线和分工

0.1 已核对主工作区 main，2.2.2，`7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`。既有索引修改、未跟踪的三份定稿、上轮并行调研和 GPU 探测脚本均保留。根目录原有 `bandscope-catalog-2gel1mxe`、四份 replay 日志等不清理。基线文件清单、根条目、旧目录、临时执行器在本地 `.local/outputs/implementation-7bcb6527/`，日志在 `.local/logs/implementation-7bcb6527/`。所有探测和测试使用独立临时目录和仓库虚拟环境，离屏禁用原生 QVTK。

集成方独占 contracts、kernel、主壳、清单版本、构建和全局导入。数据组独占 data/service.py、读取器、export。计算组负责计算调度。A 负责 workspace、crop_selection、local_enhancement、slicing。B 负责 canvas、curve_zoom_view 和积分示例实现。C 负责 spectral_analysis、persistence 和数值，定标组负责 calibration。D 负责 Agent 工程、卡片、会话界面与控制器，E 负责 runtime、operations、工具与一次性，F 负责 MCP 和目录审计。G/H 离线评估，I 独立复判。测试按同名责任划分，交叉用例单独建模块。

## 任务与依赖

| 编号 | 前置与负责人 | 核对内容及状态 |
|---|---|---|
| 0.2 | 0.1，各组与 I | 已复现。I-probe.py 固定源码分别通过 69、137 条基线断言。三点曲线在显式页范围错写为 4×3×5，另见 calibration-probe.json、A-baseline-1C.log、C-baseline.log、D-02-probe.log、E-1B-before.log、F-retry.json |
| 0.3 | 0.1，集成、E/F/I | 已核对。基线 audit_agent_tools.main 和 I-run.json 两配置退出 0，命令 53/60，运行时 94/101，MCP 92/99。A-0.3-baseline.json、E-baseline.json、I-entry-baseline-15.json、I-entry-baseline-19.json、I-expected.json 分列代理、命令与原七项 |
| 1A | 0.2，数据 | 按页与源分开核对曲线、EDC、图、路径及外部导出 |
| 1B | 0.2，E/B/C | 轴序、有效交集、逐帧裁剪、离散层、射线与积分 |
| 1C | 0.2，A | 目标失效零写入，修订和提交事件一致 |
| 1D | 0.2，数据/C，联验等 1A | 同文件独立复现，算法重算、父页和输出语义 |
| 1E | 0.2、0.3，集成/D/E/F | 试用恢复一次，连接权限与重试，E 串行接入 |
| 2A | 0.3，集成 | 八类能力、版本、普通代理权限差异、新旧作用范围 |
| 2B | 相关 1A–D、2A，C | 公开委托、七个 6、过期拒绝、重算、重开 |
| 2C | 1C、来源约定、2A，定标/数据/A | 预览取消零写，原目标确认一次和重映射 |
| 3A | 1C、2A，B | 可选读写复位通知、不同视图、热换和卸载 |
| 3B | 1D、2B，A/C | 双包组合、部分结果、降级和网格单位 |
| 3C.1–4 | 1E、2A，D/集成 | 普通会话、修改恢复、风险、四模板解包双自测 |
| 3D | 0.2，计算/集成 | 预算、16 数组回收、取消和参与方失效，联验等 2B |
| 4A、4B | 分别等 1B 或 1E 及 2A，E/F | 已知 ID、模式、stdio、目录和分层授权 |
| 4C | 3C、4A/B，D/E/F | 工程摘要、取消与写后失败、产物和历史 |
| 4D | 2B/C、3D、4A/B，集成/E/F/I | 两业务四入口，默认、撤销、迁移、嵌套和拒绝 |
| 5A | 1A–D、3B、4D，C/E/F/I | [科研题](parallel-exploration/C-task.md)逐帧判分、单位和缺测 |
| 5B | 3A/C、4C，D/E/F/I | [制作题](parallel-exploration/D-task.md)两版、试用、恢复和范围切换 |
| 5C | 0.3 设计、4A–C 后回放，G/H/E | 1、3、53 项对照，字节、轮次、失败恢复和留出反例 |
| 6 | 1–5，集成/I | 同一候选编译、严格守护、逐目录 unittest、审计、打包及空目录启动，复核差异和残留 |

## 本地开发候选 2.3.0

采用新次版本使带范围声明的包在旧宿主上明确拒绝。四个独立包分别提升修订号，官方瀑布图 2.0.3，其余 2.0.1。下表与[公开能力、最低版本和普通代理示例](../development/plugins.md#普通插件的八类能力)共同给出任务到实现、正例和拒绝用例的对应关系。专项测试组之间有交集，最终计数仅用阶段 6 的目录回归。所有表列通过日志退出码均为 0。日志和原始输出以 0.1 的两个本地目录为准，另标“输出根”的位于 `.local/outputs/`。

| 编号 | 负责文件与当前证据 | 结果与下一步 |
|---|---|---|
| 1A、1D | data/service、page_snapshots、export、persistence、spectral_analysis。输出根 bs-data-3b-scoped-final.log、bs-data-1d-check.log，C-stages.log | 三端显式页范围回读三点且无借用时间信息。五点、二维、路径与外部导出，增益 8.25/16.5、父页重映射、参数上限和二次分析通过 |
| 1B、1C | operations、one_shot、canvas、积分、workspace、crop_selection、local_enhancement。B-1B-recheck.log、A-1C-affected.log、1b-compat.log、E-freeze-cross.log | 掩膜、分组、裁剪和非连续层按真实样本核对，射线中点 4/104。无效父页、旧修订、错误焦点零写入。旧切片保留原元数据转置的两项失败已修复并回归 |
| 1E | kernel/trial、agent/projects、runtime、mcp。1e-trial.log、D-1E-recovery.log、F-4B-rerun.log | 0.3 激活失败后实例、行为及摘要回到 0.2，原工程仍可编辑。真实 stdio 配对、撤销、同号异参、重连和旧引用对照通过 |
| 2A | contracts、kernel/action_access、manifest、registry、lifecycle、shell 与独立包。I-2A-unittest.log、I-4D-integration.log | 服务代理沿用原方法集合。倍率为控制器可选协议。提交任务只允许登记在自身名下。原七项逐项核对，换名、新 ID、撤权和重启均有对照 |
| 2B、2C | spectral_analysis、calibration、ui/parameter_dialog、data/service。C-2B-confirmed.log、calibration-2c-4d-final.log | 关闭 Agent 仍可执行。能谱七个 6，原条件与当前条件分开。定标按候选重查目标、代次、选区和实例，确认后仅换算一次 |
| 3A | canvas、ui/curve_zoom_view、contracts/canvas。B-final-canvas.log、B-final-bind.log、B-final-official.log | 读、写、复位、通知独立，滚动后填 4 回读 1.25/5。清空、恢复、热换、二维绑定和三维几何通过 |
| 3B | data/entry、ui_controller、slicing/samplers、spectral_analysis。输出根 bs-data-3b-integration.log，A-3B-both.log、C-2B-3B.log | 三组中两组成功一组损坏，四入口保留逐组结果。双外部包跑通采样、预处理、谱线及下游，停用任一方可降级。差谱单位和网格不合拒绝 |
| 3C | kernel/projects、packaging、plugin_manager、shell、agent/dialog、cards、controller。3c-business.log、3c-shell2.log、D-3C-all.log | 四模板实现各自业务自测、打包与解包双测。管理器核对摘要，复制时不覆盖。试用与安装分开，修改使旧报告失效 |
| 3D | data/compute_service、kernel/lifecycle、registry。输出根 compute-3d-2b-integration.log、compute-3d-2b-builtin.log | 16 个数组可回收，保留句柄仍可取结果。公开命令再跑 8 次，8 个输入和 16 个输出可释放，回执仍可查 |
| 4A、4B | agent/runtime、tool_dispatch、tools、contracts_introspection、mcp、mcp_bridge、audit_agent_tools。E-freeze-cross.log、F-4BCD-final.log | 模式、参数、工具名、目录和拒绝投影符合实际授权。外部整写要求本连接完整读取，局改与搜索继续受限。图片单独询问 |
| 4C、4D | controller、operation_history、operations、one_shot、kernel/action_access。D-4C-combined.log、I-5-review.log、F-4D-4.log | 写前取消、写后未知、部分文件与旧编号重试均核对实际产物。四入口核对任务、来源、数值和调用次数。旧连接及在途任务撤权后不能以重新开放恢复旧授权 |
| 5A | tests/support/tr_pair、test_science_challenge、test_mcp_challenges。I-5A-grade.json、I-5A-replay.log | 内置与 MCP 的七行误差均在 1 meV 内。基准 50 meV，70 fs 上升 24 meV，150 fs 的 A 和变化缺测，B 为 −156 meV。导出、重开、非等距坐标、断线与原源保护已核 |
| 5B | tests/support/weak_signal、weak_signal_views、test_authoring_challenge、test_authoring_challenge_limits。D-5B-replay.log、I-5B-grade.json、F-5AB-3.log | 普通对话开始，两次重开、六次工程快照、26 次可见交互、11 次权限状态。A 默认 1 段，阈值 6 为 2 段，B 为 0，空白明确提示。最短改为 1 后 4 段，恢复为 1 段。故障版未替换在用版 |
| 5C | prompts、deepseek、test_agent_catalog_replay、test_agent_harness_controls。rc1-catalog.log、rc1-harness.log、I-5C-grade.json | 1/3/53 项及额外 21 路独立对照。53 项时摘要展开正常多 5,789 请求字节，纠错一次少 17,215 字节，均多一轮。保留直调、单查、全文和可选摘要。26 条离线判据均满足 |

## 6　最终候选与本地验收

相对 0.1 的工作树，按相对路径排序，逐文件计算 SHA-256 并对 JSON 清单整体取摘要。范围含程序、入口、插件、资源、依赖、脚本、打包及测试，文档另查。生产与构建清单 577 份，摘要 `81768562d0977a6516db4d92c2d2a70c7ec4a8bce1a41227cfc00a699bdfdcab`。含测试共 968 份，摘要 `573b6d2c51f0c5546a15e50d1de9d0e4df00acbc41124faa0acd9602ea8bbbf2`。首轮编译后 I 补入两个留出用例，已在 integration 分段前就位，编译和严格守护也已重跑。独立评分见本地 I-5-summary.md。改动文件清单见 responsibility.json。

仓库根目录使用 `.venv/Scripts/python.exe`，开启 `BANDSCOPE_INVARIANTS_STRICT=1`。每次由外层运行器分配本进程树的临时目录并检查实际路径，退出后清理。下列各项退出码均为 0。

- `-m compileall -q bandscope plugins scripts tests start.py` 和 `-m unittest tests.architecture.test_pluginization_invariants -v` 通过，严格守护 53 项。日志 rc1-complete-compile.log、rc1-complete-strict.log。
- `-m unittest discover -s tests/<目录> -t . -v` 每目录独立进程。共 3,985 项，零失败、零跳过、零进程崩溃。日志 rc1-<目录>.log，汇总 rc1-segments.json。严格守护在 architecture 内已计，不重复累加。
- `-m scripts.validation.audit_agent_tools` 核对随附、四个外部包、停用和重载，合计 110 项工具、缺项 0。MCP 两配置 101/108 项。工具数量只用于对照。另跑 `scripts/validation/verify_v2_plugin_release.py`，四包数值和交互自测、离线目录校验与安装生命周期通过。
- `scripts/release/check_release_version.py v2.3.0` 只检查版本字符串。环境未提供签名变量，改用发布文档指定的本地受控文件执行 `scripts/release/sign_plugin.py --check-only --key-file .local/maintainer/plugin-signing-key.pem` 核对通过。未签发正式资产。
- `-m PyInstaller --noconfirm` 使用仓库 CPU 与 NVIDIA 两份 spec，工作区和输出均定向至本轮本地 rc1 目录。两个构型均通过 `scripts/validation/qa_wave6/qa6/frozen_static_check.py`，报告 rc1/cpu-static.json、rc1/nvidia-static.json。构建日志有 Qt SQL 的 LIBPQ 和 GPU 可选 cuTENSOR 依赖警告。
- 源码和两种开发冻结包均用 `--smoke --data-root <空目录>` 启动。最初创建 AppContainer 被拒，改用只对本轮两个可执行文件生效的临时 IPv4/IPv6 出站阻断。回读规则后从空工作目录首启，三个回执均为 15 个随附插件激活、健康、未进入安全模式、无隔离项，测试结束已关闭临时会话。日志 rc1-source-start.log、rc1-start-BandScope.log、rc1-start-BandScope_NVIDIA.log。

| architecture | kernel | builtin | core | processing | rendering | exporting | ui | integration | plugins | release |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 53 | 143 | 2271 | 313 | 175 | 221 | 238 | 108 | 223 | 220 | 20 |

I 复判后已按实现修订插件指南中的宿主下限、当前宿主检查、派生体登记、二维维序和手动发起方边界。最终核对的 968 份文件与验收候选逐项相同，242 个本地文档链接均能找到目标。`git diff --check` 通过，`git status --short -uall` 保留基线全部 20 项，根目录无新增残留。核对日志为 rc1-final-id.log 和 rc1-final-review.log。

## 后续验收边界

本轮只验合成数据、离屏 Qt、脚本模型、本机协议和开发冻结包。未验真人首次使用与原生 QVTK 桌面像素，未做真实模型两模型三引导对照、外部厂商客户端、目标硬件 CUDA 计算、安装器、标签 CI 或正式发布。后续有相应环境和授权时按[分阶段判据](bandscope-implementation-stages.md)补做。制作题首个采集器未创建 QApplication，记录保留在本地 D-5B-4eea0a89/interaction.json，复验使用 D-5B-cdee2480/interaction.json。临时目录和根目录检查与早期失败日志分开保留。
