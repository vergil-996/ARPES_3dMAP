# 开发与测试

所有示例从仓库根目录执行。Windows 可用 `.venv\Scripts\python.exe` 替代 `python`。

## 环境与启动

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe start.py
```

主程序位于 `bandscope/`，无需 `pip install -e .`。`start.py` 负责分流：`python start.py` 交给 `bandscope.kernel.bootstrap.main`（先配置 Qt 高 DPI 与插件路径，再创建 QApplication、启动内核并发现/激活随附与外部插件），`python start.py --agent-mcp <目标>` 直接交给 `bandscope.builtin.agent.mcp_bridge.main`（不创建 QApplication）。可用 `python -m bandscope.kernel.bootstrap --smoke`（建议同时设置 `QT_QPA_PLATFORM=offscreen`）只打印启动回执并退出，用于离屏自检引导链。应用图标依据源码或冻结目录由 `bandscope.core.resources.resource_path` 解析。

## 架构守护（严格模式）

`tests/architecture/test_pluginization_invariants.py` 用 AST 静态解析检查四条铁律：单向依赖（`kernel/` 不导入 `builtin/*` 与 `plugins/*`；`contracts/` 除 `ui.py` 外不导入 PyQt5/VTK/Matplotlib/pyvista/siui；共享纯库不导入 `builtin/*` 与 `plugins/*` 且导入无副作用；插件不互相私导、不导入主窗口）、零业务特判（通用层与共享纯库不硬编码业务 `page_kind` 分派，`bandscope/core/view_recipe.py` 的 Schema 1–7 迁移白名单除外）、随附清单与 `bandscope/builtin/` 目录一致、旧架构清退。

旧文件删除与白名单清零检查只在严格模式下执行（未启用时相关用例 `skip`）：

```powershell
$env:BANDSCOPE_INVARIANTS_STRICT = '1'
python -m unittest tests.architecture.test_pluginization_invariants -v
Remove-Item Env:BANDSCOPE_INVARIANTS_STRICT
```

CI 的 `.github/workflows/tests.yml` 先以严格模式跑这项守护，再按目录分段回归；本地提交前若改动涉及跨模块导入、目录迁移或契约，请同样以严格模式运行。禁止通过往白名单里加条目让测试变绿。

## 自动化回归（按目录分段）

发布前的本机测试范围见[构建与发布](releasing.md#发布前检查)。低风险修订版默认运行受影响模块测试和相关集成测试，主版本、次版本和高风险修订版按目录跑完全量回归。所有版本均保留本机严格架构守护、发布链路预检及标签 CI 完整回归。

测试全部位于 `tests/`，用合成数据与临时目录，不读取 `.local/data/`、用户注册表、凭据或已安装插件。测试按责任目录组织：`tests/architecture/`、`tests/kernel/`、`tests/builtin/`、`tests/core/`、`tests/processing/`、`tests/rendering/`、`tests/exporting/`、`tests/ui/`、`tests/integration/`、`tests/plugins/`、`tests/release/`；`tests/support/` 只放合成数据与隔离辅助。

单进程连续运行大量 Qt/VTK 原生用例可能被静默打断（退出码异常、无失败用例输出），因此 CI 在每个子目录各起一个进程：

```powershell
python -m compileall -q bandscope plugins scripts tests start.py
$env:BANDSCOPE_INVARIANTS_STRICT = '1'
python -m unittest tests.architecture.test_pluginization_invariants
$dirs = Get-ChildItem tests -Directory | Where-Object { $_.Name -ne '__pycache__' -and $_.Name -ne 'support' } | Select-Object -ExpandProperty Name
foreach ($d in $dirs) {
    python -m unittest discover -s "tests/$d" -t .
    if ($LASTEXITCODE -ne 0) { throw "Regression failed in: $d" }
}
```

本地需要单进程跑全量时也可用 `python -m unittest discover -s tests -t . -v`，但出现原生崩溃时请改为按目录或模块分段重跑定位。单独运行某一目录：

```powershell
python -m unittest discover -s tests/kernel -t . -v
python -m unittest discover -s tests/builtin -t . -v
python -m unittest discover -s tests/plugins -t . -v
python -m unittest tests.kernel.test_packaging_trust tests.kernel.test_plugin_manager tests.kernel.test_plugin_store tests.kernel.test_projects_trial tests.kernel.test_selftest_runner -v
```

常用测试入口：

- 内核与插件化：`tests/kernel/test_compat_manifest.py`、`test_packaging_trust.py`、`test_plugin_store.py`、`test_plugin_manager.py`、`test_policy.py`、`test_registry_lifecycle.py`、`test_provider_recovery.py`、`test_projects_trial.py`、`test_selftest_runner.py`、`test_trial_host_injection.py`、`test_bootstrap.py`、`test_context_conformance.py`、`test_authority_rules.py`。
- 随附插件：`tests/builtin/` 按职责分为 `test_shell_*`、`test_workspace_*`、`test_canvas_*`、`test_data_*`、`test_display_controls_*`、`test_denoise_*`、`test_crop_selection_*`、`test_local_enhancement*`、`test_slicing_*`、`test_spectral_analysis_*`、`test_calibration_*`、`test_persistence*`、`test_export*`、`test_updates_*`、`test_agent_*`。
- 官方外部插件：`tests/plugins/`（含 `test_official_plugin_selftests.py`、`test_official_plugins_integration.py`、`test_command_reregistration.py` 及 `flat_band_opacity/`、`integral_demo/`、`edc_waterfall/`、`voxel_swarm_intro/` 的业务测试）。
- 发布链路：`python scripts/validation/verify_v2_plugin_release.py` 分进程运行插件发布预检，包含 `tests/release/test_plugin_release.py`（临时密钥、真实官方插件包、跨版本签名目录与防回退）、`tests/release/test_publish_matelab.py`；`scripts/release/*` 与目录/签名逻辑由 `tests/kernel/test_packaging_trust.py`、`tests/builtin/test_updates_catalog.py`、`tests/builtin/test_updates_official_download.py`、`tests/release/test_publish_matelab.py` 覆盖。

## 存储管理验证

本地测试和探测由外层进程在 `.local/outputs/` 下创建本次专用目录。仅对子进程设置同一绝对路径的 `TMPDIR`、`TEMP`、`TMP`，先用 `tempfile.gettempdir()` 核对。涉及账户位置时，还应将测试进程的 `LOCALAPPDATA`、`APPDATA` 指向该临时树内的专用子目录。日志另存 `.local/logs/`。结束、超时或崩溃后等待相关进程退出，在 `finally` 核对归属并只删除本轮目录，最后检查仓库根目录有无新增残留。

显式 `--data-root` 优先。未指定时，`--smoke`、离屏启动与自测入口使用独立临时目录，跳过安装版位置选择和迁移。存储用例可以向 `KernelRuntime` 注入 `StoragePaths`，分别设置合成数据和缓存目录。安装版的首启、重启和旧副本确认需要另外验收，见[安装与存储验收](releasing.md#安装与存储验收)。

在完成上述隔离的进程中，按责任模块运行以下检查。

```powershell
python -m unittest tests.kernel.test_storage_paths tests.kernel.test_storage_cleanup tests.kernel.test_storage_migration
python -m unittest tests.builtin.test_shell_storage tests.builtin.test_storage_consumers tests.builtin.test_updates_storage tests.integration.test_storage_migration
python -m unittest tests.builtin.test_data_compute tests.builtin.test_data_async_load tests.builtin.test_persistence_phase5 tests.integration.test_data_export_reader
python -m unittest tests.builtin.test_export_blender_recipe_export tests.exporting.test_recipe_export tests.builtin.test_agent_session_storage tests.release.test_frozen_static_check
```

核对同名不同内容的 NPZ 和不兼容的读取器能否被拒绝，MAT 卸载前是否仍占用临时目录，取消或失败后是否释放。另检查 Blender 回滚再次失败时保留的原件与提示路径。一次性计算的模拟运行器只覆盖输入、结果及目录生命周期，真实 Windows 受限子进程需另验读写边界。

两种 Windows 冻结程序完成静态审计后，在上述隔离环境中分别运行无参数验证。脚本将干净的程序树复制到带中文和空格的独立路径，从不同工作目录启动，在临时桌面核对主窗口、关闭重启、数据根与缓存根的身份。第二次启动用合成回执核对更新包回收，保留无记录的同名副本。正式安装器写入回执的检查仍须在独立 Windows 测试账户执行。

```powershell
python -m scripts.validation.qa_wave6.qa6.verify_storage_startup --exe dist/BandScope/BandScope.exe --out-dir .local/outputs/storage-check/cpu
python -m scripts.validation.qa_wave6.qa6.verify_storage_startup --exe dist/BandScope_NVIDIA/BandScope_NVIDIA.exe --out-dir .local/outputs/storage-check/nvidia
```

## 离屏规则

- 自动化测试默认在 `QT_QPA_PLATFORM=offscreen` 下运行；`tests/__init__.py` 会设置该默认值并通过 `tests/support/environment.py` 的 `isolate_runtime()` 把 `BANDSCOPE_EXTENSION_ROOT`、`BANDSCOPE_AGENT_HOME`、`BANDSCOPE_PERSONAL_ROOT`、`BANDSCOPE_ISOLATION_VERDICT`、Agent 凭据前缀与 `QSettings` 重定向到临时目录，并调用 `bandscope.kernel.bootstrap` 的 Qt 高 DPI/插件路径配置。
- 2D 画布使用真实 `BandScopeFigureCanvas`（Matplotlib Agg 后端，位于 `bandscope/ui/mpl_canvas.py`）。
- 3D 画布使用 `OffscreenCanvas3DTestSurface`（位于 `bandscope/builtin/canvas/test_surfaces.py`，经扩展点 `ext.canvas_test_surfaces` 提供给内核自测宿主）：它是纯数学射线/包围盒投影 + 声明式叠加层状态机，不创建 `QWidget`，**禁止在 `offscreen` 平台嵌入原生 Win32 `QVTKRenderWindowInteractor`**，以规避 Windows 离屏原生崩溃。需要真实嵌入 VTK 的桌面验收应另用 `QT_QPA_PLATFORM=windows` 的原生窗口模式，不与离屏回归混跑。
- 插件离屏自测的详细约定见[插件开发](plugins.md)：`tests/selftest.json` 数值自测与 `tests/ui_selftest.py::run(driver)` 交互自测在独立子进程（`bandscope.kernel._selftest_child`）中运行，使用临时工程副本、临时设置/插件目录与 Windows Job Object 限额（默认超时 45 秒、内存 2048 MB、最多 4 个进程），不触碰用户设置、实验文件或主窗口运行态。
- 像素断言使用 `tests/support/pixels.py` 的 `render_unit_image`（设备比例 1:1 逻辑像素渲染），浮点比较用 `assert_allclose`，不要写死跨版本会变的属性名、绝对色值或数据坐标点击容差；新增控件行或字体度量变化会移动 axes，应按当前布局换算逻辑坐标。截图是否适合科研出图仍需人工复核。
- 没有可用 OpenGL 的机器（如部分 CI runner）由 `tests/support/environment.py` 的 `requires_opengl` 探测并整类跳过渲染用例，而不是让原生崩溃带走进程。

## 数值基线

`scripts/validation/v2_numeric_baseline.py` 是 Wave 0 冻结的 Gate 0 科学分析合成数值基线：固定 6×7×8×3 合成四维数据上逐一运行当前公开数值路径（`bandscope.processing` / `bandscope.core` 的 EDC、Energy DOS、sliding DOS、二阶导、路径切片、动量/能量定标、裁剪与旋转掩膜、局部增强、去噪、高斯平滑等）；共 26 项数组（其中 `fixture.raw4` / `fixture.raw3` 是输入自摘要、`axis_integral.sum` 是对照公式，其余 23 项来自生产数值入口）。基线只通过 Wave 5 后仍存在的纯库入口运行，不依赖已删除的旧单体。

```powershell
python scripts/validation/v2_numeric_baseline.py
python scripts/validation/v2_numeric_baseline.py --compare .local/outputs/v2-baseline
```

默认生成到 `.local/outputs/v2-baseline/`（不提交）；`--compare` 校验存储数组与清单摘要一致、逐项比较数组形状、dtype、最大绝对偏差与 `meta`，并报告基线里未登记的数组；默认容差 `--rtol 1e-5`、`--atol 1e-6`，超出返回退出码 1。

## 测试支撑与合成数据

- `tests/support/environment.py`：`isolate_runtime()`（隔离设置/扩展/Agent 根）与 `requires_opengl` 探测。
- `tests/support/plugins.py`：`test_signing_key()` / `sign_archive()`，用临时 Ed25519 密钥与 `bandscope.kernel.trust` 构造合成签名 sidecar，不依赖正式发布密钥。
- `tests/support/blender.py`：`make_blender_snapshot()` 生成确定性 3D 快照（`PublicationSnapshot`）。
- `tests/support/view_recipe.py`：`synthetic_npz()` 生成小型合成 NPZ，`recipe_document()` 生成配方输入（不依赖宿主窗口或 OpenGL）。
- `tests/support/plugin2_harness.py`：插件协议 2.0 一致性测试替身（`HarnessKernel`、`run_conformance` 等）；`tests/support/publication.py`、`enhancement.py`、`agent_science.py` 提供导出、增强与 Agent 科学分析的共享构造器；`tests/support/pixels.py` 提供 1:1 逻辑像素渲染。

新测试不得依赖本机实验文件、用户注册表设置或已安装插件；复用上述合成数据与隔离辅助。加载 NPZ 时后台摘要线程在 Windows 上可能短暂持有文件句柄，`tests/__init__.py` 对 `TemporaryDirectory` 清理做 5 秒有界重试（仅清理动作，断言不变）；不要通过删除断言绕过。

## Agent 工具审查与离线验收

2.3.0 本地联验使用合成数据和临时制作工程。先按仓库根目录约定隔离临时目录，再在仓库虚拟环境执行以下命令。每条命令单独起进程。

```powershell
python -m unittest tests.integration.test_action_access_migration tests.integration.test_action_access_cross_entry tests.integration.test_action_lifetime tests.integration.test_delegation_holdout -v
python -m unittest tests.integration.test_c_spectral_public tests.integration.test_c_spectral_stale tests.integration.test_spectral_cross_entry tests.integration.test_calibration_delegation tests.integration.test_calibration_cross_entry -v
python -m unittest tests.integration.test_science_challenge tests.integration.test_authoring_challenge tests.integration.test_authoring_challenge_limits tests.integration.test_mcp_challenges -v
python -m tests.builtin.test_agent_catalog_replay
python -m tests.builtin.test_agent_harness_controls
```

首组覆盖旧七项、作者和用户范围、缓存、撤权和重新开放。第二组核对普通插件、画布菜单、内置运行时和本机协议。第三组要求回读已经生成的数表、曲线、插件控件、工程和运行版本。最后两项输出逐次目录开销和保留对照，验证工具投影、提示、模式、取消、超时和错误恢复。使用本机协议、真实 stdio 进程或脚本模型时，分别记录使用的入口，不能由此推断第三方客户端兼容性或真实模型表现。

从仓库根目录执行 `python -m scripts.validation.audit_agent_tools`。脚本使用临时内核目录，加载随附插件和四个仓库内的独立官方插件，核对目录、入口、MCP 参数、非法字段拒绝、独立插件停用和重新加载。结果写入 `.local/outputs/agent-catalog.json`。目录审查不代表所有动作都已实际执行。

附加 `--wse2` 时，脚本从默认样本提取 0 fs 帧，沿用[价带顶复盘](../handoffs/agent-vbm-slice-gap-2026-12-12.md)的独立参考位置，在 E 索引 96–100 投影上寻峰。通过脚本模拟模型回复，走对话控制器、工具授权、后台计算与插件命令。要求六个峰与六个参考区一一对应，各中心距参考位置小于 0.18 Å⁻¹，并核对 18 个逐层峰值和最终框选范围。输出 `.local/outputs/agent-wse2.json` 和由选区回读结果绘制的 `agent-wse2.png`。此项不调用外部模型，不能替代自主选择能量窗或桌面窗口视觉验收。

## Agent 并行与模型压力测试

单元测试使用合成输入和脚本回复，命令在根目录执行。按本页临时目录约定隔离每个进程。

```powershell
python -m unittest tests.integration.test_agent_parallel_stress tests.integration.test_stress_scenarios tests.integration.test_stress_protocol tests.integration.test_stress_plugin_check -v
python -m unittest tests.builtin.test_agent_numeric_schema tests.builtin.test_f_agent_operations tests.builtin.test_g_live_controller tests.builtin.test_e_live_conflicts tests.builtin.test_d_live_project_conflicts -v
```

真实模型验证单独运行，需要本机已保存的 DeepSeek 服务，会产生 API 费用。在仓库根目录为本次运行分配新的输出路径。下面示例让两个分析会话和两个制作会话共用一个隔离宿主。相同输出目录不会重复使用。

```powershell
python -m scripts.validation.agent_stress.live --live --tasks A01 P02 A03 P04 --output .local/outputs/example-live
python -m scripts.validation.agent_stress.contention --live --out .local/outputs/example-contention.json
```

`A01` 至 `A10` 读取合成数据，`P01` 至 `P10` 制作同题工程。程序核对主请求实际使用的 `high` 档，记录请求时间区间、工具名、简要回执、用量和读回产物。制作工具限于查询、编辑和静态检查。对话不包含独立参考值、留出输入或真实实验文件。

运行 `python -m scripts.validation.agent_stress.grade --out .local/outputs/example-grade.json <本轮各输出目录>`。同一轮每项只能出现一次。缺题、判据失败和实际请求缺失均记为未通过。判分器对生成的业务函数仅解释受限数值语法。解释器无法识别的语法需另行检查。

**试用会执行插件代码。** 先完整审核源码与清单，确认无越权操作且仅开放手动范围，再独立记录各文件的 SHA-256。每项记录形如 `{"P01":{"ok":true,"files":{"entry.py":"…","analysis.py":"…","plugin.json":"…"}}}`。切勿让待测模型自己生成审核结论。以 `python -m scripts.validation.agent_stress.trial --review <审核记录> --out <试用报告> <本轮插件输出目录>` 复核摘要，在临时宿主内注册、调用、比对、结束试用并检查资源撤回。该步骤使用当前用户权限。

对一轮已试用的工程，执行 `python -m scripts.validation.agent_stress.recheck --report <判分报告> --trials <试用报告> --output <新目录>` 比对独立测量和插件结果。它默认离线列出分歧帧。另加 `--live` 才会启动一轮真实复算，提示中只追加帧号与核对要求。首次得分和复算结果分别保存。详见[本轮验收记录](../handoffs/bandscope-agent-pressure.md)。

### Agent 十项极限任务

[实施记录](../archive/bandscope-agent-extreme/implementation.md)按普通入口首轮、模型恢复、必要的用户选择、外部纠正和时序回放分开计数。下面的入口与前面的二十项分析和制作题分别计分。每次用新的本地目录，按本页开头的临时目录规定启动及清理进程。用同一内核内的并发会话施压，避免在同一台机器并发启动大量 Qt、VTK 或科学计算进程。入场前检查系统可用物理内存及提交余量，内存不足时排队，禁止通过耗尽系统内存模拟故障。

真实服务组需要明确授权、有费用。只给模型合成样品。以下命令从仓库根运行，每次选一条。目录和文件名仅为示例。用进程级 `BANDSCOPE_STRESS_MODEL` 选择 `deepseek-flash`（已保存的官方服务，high）或 `MiniMax-M4`（当前登录会话的专用测试凭据，max）。显式选择后，缺少凭据就停止。M4 测试凭据从 Windows 凭据管理器的 `BandScopeTests/AgentStress/Session` 读取，与用户的默认服务隔离。测试入口在 HTTPS 请求前检查实际目标、模型和思考档位。不同服务使用独立会话和输出目录，不跨服务重放。原始凭据不得放入命令、仓库或验收报告。

```powershell
python -m scripts.validation.agent_stress.author --live --matrix 0 120 --out .local/outputs/example-01
python -m scripts.validation.agent_stress.science_live --live --case 02 --branch normal --output .local/outputs/example-02
python -m scripts.validation.agent_stress.science_live --live --case 03 --branch perturb --output .local/outputs/example-03
python -m scripts.validation.agent_stress.science_parallel --live --output .local/outputs/example-04
python -m scripts.validation.agent_stress.views --live --out .local/outputs/example-07
python -m scripts.validation.agent_stress.delivery --live --count 64 --existing --output .local/outputs/example-08
python -m scripts.validation.agent_stress.delivery_resume --live --count 64 --interrupt-after 33 --output .local/outputs/example-08-resume
python -m scripts.validation.agent_stress.delivery_resume --live --count 64 --interrupt-after 33 --fail-session --output .local/outputs/example-08-save
python -m scripts.validation.agent_stress.delivery --live --count 64 --existing --fault write_intent --fault-after 24 --output .local/outputs/example-08-intent
python -m scripts.validation.agent_stress.delivery --live --count 64 --existing --fault lose_receipt --fault-after 61 --output .local/outputs/example-08-lost
python -m scripts.validation.agent_stress.continuity --live --turns 300 --output .local/outputs/example-09
python -m scripts.validation.agent_stress.continuity_projects --live --output .local/outputs/example-09-projects
```

05、06 的 `author_science` 和 `author_versions` 涉及模型生成代码和试用，先查看 `--help`，在独立空白宿主进行，逐次审核即将运行的版本，不能承接用户实际工程。受限运行环境不可用时须记录拒绝，禁止切到普通 Python 执行一次性代码。试用、插件自测和原生操作单独核验。真实 WSe₂ 仅在离线核对脚本中使用。

08 的 `--fault-after` 指已经写成的文件数。用 `--fail-session` 让随后的会话 JSON 替换失败，重启时仅读入最后一次成功落盘的会话。若卡片明确询问缺回执的文件，验收者独立检查旧件后作出保留或另存的选择。该步骤计入用户选择，不能算成宿主已凭写入记录验证成功。完整的 64 对文件可用以下命令在本地独立复查。验证器比较每条曲线的九个顶点、标题数字的一致性、CSV 全部行和文件摘要。所有批次应使用相同主题和字体。

```powershell
python -m scripts.validation.agent_stress.delivery_audit --output .local/outputs/example-08-check.json .local/outputs/example-08 .local/outputs/example-08-resume
```

为 `continuity_projects` 加 `--stop` 验证明示停止。工程重新读入后，用户单说“继续”不能扩大已完成的单文件编辑范围。用 `--recheck` 代替 `--live` 可仅核对现有样本的文件摘要和受限数值表达式，不重新生成工程。验证器不能识别的语法须保留为未判定。单独用 `continuity --live --review-recovery` 测试模型复算时，首答来自受控注入，自动再请求才连接真实服务。

下列命令使用确定性时序或本地回环服务。检查进程退出码、报告和实际副作用三者，包括旧文件完整性、迟到回调和授权拒绝后零写入。仅有日志中的成功回执不能证明完成。原生窗口的首帧和拾取另做桌面验收。

```powershell
python -m scripts.validation.agent_stress.author_races --count 100 --out .local/outputs/example-06-races
python -m scripts.validation.agent_stress.views_replay --layers 64 --loops 100 --out .local/outputs/example-07-replay
python -m scripts.validation.agent_stress.delivery_replay --cycles 100 --output .local/outputs/example-08-replay
python -m scripts.validation.agent_stress.delivery_replay --same-name --cycles 100 --output .local/outputs/example-08-concurrent
python -m scripts.validation.agent_stress.delivery_replay --refusals-only --cycles 100 --output .local/outputs/example-08-denied
python -m scripts.validation.agent_stress.restart_delivery --output .local/outputs/example-08-restart
python -m scripts.validation.agent_stress.recovery --cycles 100 --output .local/outputs/example-09-replay
python -m scripts.validation.agent_stress.soak --qualify-hourly --seed 2786431 --out .local/outputs/example-10-hourly
python -m scripts.validation.agent_stress.soak --qualify --continuous --endpoint --rounds 480 --period 30 --seed 2786431 --out .local/outputs/example-10
```

10 需保存实际时间轴与种子，逐轮核对结果和资源回收。按首尾时间与额外端点核对持续时长。加速、重启续跑和中断的记录必须单列。实际模型请求并行度以请求起止区间的交集为准，不能用队列长度或活跃会话数代替。

## 真实数据与视觉验收（1.x 历史遗留说明）

`scripts/validation/` 与 `scripts/diagnostics/` 中仍有 86 个依赖已删除 1.x 模块（旧单体、旧插件宿主、旧 Agent、旧业务控件与 1.x 测试支撑件）的脚本。它们**属于 1.x 历史遗留、已失效**，**尚未删除**，去留由维护者确认，清单与逐条依赖见 [Wave 5 旧脚本清单](../handoffs/wave5-legacy-scripts.md)。不要按旧文档或旧交接运行这些脚本，也不要把它们写成仍可用的现行验收入口。

当前 2.0 仍保留并使用的验证入口：`scripts/validation/v2_numeric_baseline.py`（数值基线）；`scripts/validation/verify_matelab_release.py`（发布后只读核对 MatElab 记录，已改指 2.0 模块，只读命令可用）；`scripts/diagnostics/agent_session_report.py`（标准库汇总导出的会话记录包或会话 JSON）。真实数据 `.local/data/WSe2_step.npz` 与 `.local/outputs/` 仅用于需要真实数据的手动验收，自动化测试一律不依赖它。

## 未执行项（Wave 5 收口 / Merge Gate 5）

以下项目不在本文档记为已通过，由 R0 在 Merge Gate 5 统一验收并记录：

- 真实 `deepseek-flash` 模型联调（留给 Wave 6 / R11）；
- 真实 Blender `.blend` 导出与回读；
- 真实 Illustrator `.ai` 转换；
- NVIDIA 构建（`requirements-gpu-cu13.txt` 与 `ARPES_3dMAP_gpu.spec`）；
- 冻结包安装器（Inno Setup）构建与安装；
- 维护者人工视觉复核。

CPU 开发冻结包（`packaging/pyinstaller/ARPES_3dMAP.spec`）已在 Merge Gate 5 构建并验证：零 `plugins/` 泄漏，断网 + 空数据目录 `--smoke` 首启激活 15 个随附插件（`ok: true` / `healthy: true` / `safe_mode: false`）。这只覆盖开发冻结包，不等于安装器验收。

自动化测试验证契约与行为；正式验收结论要写明数据来源、运行环境、检查范围与未执行项目，不得用自动截图代替人工视觉复核。
