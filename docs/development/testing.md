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

从仓库根目录执行 `python -m scripts.validation.audit_agent_tools`。脚本使用临时内核目录，加载随附插件和四个仓库内的独立官方插件，核对目录、入口、MCP 参数、非法字段拒绝、独立插件停用和重新加载。结果写入 `.local/outputs/agent-catalog.json`。目录审查不代表所有动作都已实际执行。

附加 `--wse2` 时，脚本从默认样本提取 0 fs 帧，沿用[价带顶复盘](../handoffs/agent-vbm-slice-gap-2026-12-12.md)的独立参考位置，在 E 索引 96–100 投影上寻峰。通过脚本模拟模型回复，走对话控制器、工具授权、后台计算与插件命令。要求六个峰与六个参考区一一对应，各中心距参考位置小于 0.18 Å⁻¹，并核对 18 个逐层峰值和最终框选范围。输出 `.local/outputs/agent-wse2.json` 和由选区回读结果绘制的 `agent-wse2.png`。此项不调用外部模型，不能替代自主选择能量窗或桌面窗口视觉验收。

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
