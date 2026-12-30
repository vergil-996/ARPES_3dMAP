# 目录与模块地图

当前架构目标见 [BandScope 2.0 全面插件化总计划](../plans/full-pluginization.md) 与 [插件协议与核心服务契约规范](../plans/full-pluginization-contracts.md)。主程序已在 Wave 5 收口为「微内核 + 冻结契约 + 15 个随附插件 + 共享纯库」，旧单体与 1.x 业务实现已删除。

## 启动与分层

```mermaid
flowchart LR
  Entry[start.py] --> Kernel[kernel：微内核与生命周期]
  Entry -->|--agent-mcp| Bridge[builtin.agent.mcp_bridge]
  Kernel --> Contracts[contracts：公共契约 2.0-rc1]
  Kernel --> Builtin[builtin：15 个随附插件]
  Kernel --> Store[(data_root/plugins)]
  Builtin --> Contracts
  External[plugins/<id>：外部插件] --> Contracts
  Builtin --> Shared[core / processing / rendering / ui / exporting 共享纯库]
  Builtin --> UI[contracts.ui：唯一允许 Qt 的契约]
```

- `start.py`：唯一源码启动入口。无参数转发 `bandscope.kernel.bootstrap.main`；`--agent-mcp <目标>` 在创建 QApplication 前直接转发 `bandscope.builtin.agent.mcp_bridge.main`。冻结版 `BandScope.exe` 使用同一 `start.py`。
- `bandscope/app/startup.py`：旧启动入口的薄转发（`main` → `bandscope.kernel.bootstrap.main`，`resource_path` → `bandscope.core.resources.resource_path`），导入期不配置 Qt、不创建窗口。
- 依赖方向：`bandscope/contracts/` 定义服务、扩展点、数据结构与错误码；`bandscope/kernel/` 不导入 `bandscope.builtin.*` 或 `plugins.*`；`core`、`processing`、`rendering`、`ui`、`exporting` 为共享纯库，不导入 `builtin/*` 或 `plugins/*` 且导入无副作用；插件之间不互相私导，插件不导入主窗口或宿主内部实现。

## 显示语言与出图语言

- 启动时由 `bandscope/kernel/language_startup.py` 选择界面语言。顶栏和通用设置共用 `bandscope/builtin/shell/language.py`。语言偏好与出版图默认值分别保存。
- `bandscope/core/i18n.py` 管理 `assets/ui/i18n/` 及各插件的 `i18n/` 词典。`bandscope/ui/i18n.py` 原位刷新 Qt 控件。插件使用只读服务 `kernel.i18n` 和 [PluginText](../development/plugins.md#语言服务与实时刷新)。
- 工作区的自动图注使用英语。`bandscope/exporting/publication_text.py` 按单图选择、复现记录和全局默认解析出版图语言。用户标题、单位、数据字段和协议标识保持原值。

## 公共契约 `bandscope/contracts/`

`CONTRACTS_VERSION = "2.0-rc1"`；除 `ui.py` 外全部不导入 Qt / VTK，导入无副作用。

| 模块 | 内容 |
|---|---|
| `plugin.py` | `BandScopePlugin`、`PluginContext`、`Disposable`、`PluginManifestV2`、`PluginContributions`、`SelfTestDeclaration`、`ServiceDeclaration`、`PluginOrigin`、`ServiceRole`、`StateSnapshot`、`PluginSettingsStore`、`validate_plugin_id`；常量 `MANIFEST_VERSION=2`、`API_VERSION="2.0"`、`REQUIRES_APP=">=2.0.0,<3.0.0"`、`RESERVED_ID_PREFIX="builtin."`、`PLUGIN_ID_PATTERN`。 |
| `services.py` | 9 个核心服务 ID（`core.shell/workspace/data/compute/canvas/persistence/export/updates/agent`）、10 个扩展点 ID、事件主题、旧版布局参考值 `MAX_VIEWS=6`、`SourceRecord`/`PageRecord`/`ViewRecord`/`WorkspaceReceipt` 及 `IWorkspaceService`、`IDataService`、`IComputeService`、`ICanvasService`、`IPersistenceService`、`IExportService`、`IAgentService`、`IUpdateService` Protocol。 |
| `data.py` | 只读数据快照 `DataSnapshot`、`AxisSpec`、`ScanAxisSpec`、`DataScope`、`DataKind`、`Curve`、`Map2D`、`Volume3D`、`Volume4D`、`NumericVolumeResult`、`SourceReceipt`、`SourceTransformProvider`、`BlockSource`。 |
| `compute.py` | `TaskState`、`TaskHandle`、`CancelToken`、`ProgressCallback`、`ResourceBudget`、`NumericBlock` 与资源上限常量。 |
| `canvas.py` | `PointerEvent2D/3D`、`RaySegment3D`、`RayProfile3D`、`EventAction`、`OverlaySpec` 各族原语、`OverlayLayerHandle`、`CanvasTool`、`CanvasToolProvider`、`PageTypeProvider`、`PageViewController`、`VolumeDisplayHook`、`OffscreenCanvas2DTestSurface` / `OffscreenCanvas3DTestSurface` 与 `CanvasTestSurfaceProvider`。 |
| `persistence.py` | 配方 Schema 8（`RECIPE_SCHEMA_VERSION=8`，保留 1–7 迁移链）、`PageStateEnvelope`、`RecipeSchema8`、`MissingPluginPlaceholder`、`PersistenceReceipt`、`ExporterProvider`、`ExportPayload`、`ExportReceipt`。 |
| `agent.py` | `AuthorizationClass`、`AuthorizationLevel`、`AuthorizationDecision`、`AUTHORIZATION_MATRIX`、`authorization_decision`、`AgentToolContribution`、`SelfTestReport`、`TestHarnessDriver`。 |
| `ui.py` | 唯一允许导入 PyQt5 的契约：`SLOT_IDS`、`ANCHOR_IDS`、`ANCHOR_POSITIONS`、`REGION_IDS`、`AnchorSpec`、`WorkspaceContext`、`VisibilityPredicate`、`SlotContribution`、`SettingsPageSpec`、`RegionContribution`、`CommandReceipt`、`IShellService`。 |
| `errors.py` | `ErrorCode` 稳定错误码枚举、`BandScopeError`、`ContractError`、`LegacyPluginRejected`、`StalePluginInstanceError` 等异常类型。 |

## 微内核 `bandscope/kernel/`

零业务逻辑，只依赖标准库、`bandscope.contracts` 与内核模块；不导入 `builtin/*` 或 `plugins/*`。

| 模块 | 职责 |
|---|---|
| `bootstrap.py` | Qt 高 DPI 与插件路径配置、`KernelRuntime.boot()` 引导、`--smoke` 摘要、安全恢复窗口、`register_agent_mcp_handler` 与 `--agent-mcp` 分流、外壳主窗口展示。 |
| `storage_startup.py`、`storage_location.py`、`storage_fs.py`、`storage_paths.py` | 首启选择与恢复、账户位置记录、目录身份与写入检查、实例锁、数据与缓存位置解析、临时任务占用保护。 |
| `storage_admin.py`、`storage_cleanup.py` | 管理页授权入口、占用统计、限时预览和清理前复查。 |
| `storage_migration.py`、`storage_history.py` | 持久数据识别、按文件复制与校验、迁移记录、旧副本对比、另存与移除。 |
| `lifecycle.py` | `KernelRuntime`、`PluginInstance`、插件状态机、DAG 激活与逆序卸载、原子激活回滚、封口上下文与服务代理、热重载状态迁移、插件设置存储（`data_root/settings/<id>.json`）、插件数据目录（`data_root/plugin-data/<id>/`）、核心提供者健康回退。 |
| `registry.py` | `ServiceRegistry`、`ExtensionPointRegistry`、`EventBus`、`ServiceProxy`（`instance_token` 校验与过期拒绝）、`make_disposable`。 |
| `discovery.py` | 读取 `builtin/product_manifest.json`（`load_product_manifest`）并发现随附插件与外部插件目录（`discover_bundled`、`discover_external_root`、`discover_all`），只做静态清单扫描。 |
| `manifest.py` | `PluginManifestV2` 读取与静态校验（`validate_manifest_payload`、`load_manifest_file`、`load_manifest_dir`、`require_manifest_payload`、`split_entry_point`），不导入插件源码。 |
| `compat.py` | 版本与兼容判定（`check_legacy`、`evaluate_compatibility`、`parse_requires_app`、`is_supported_api_version`）；`KERNEL_APP_VERSION="2.3.0"`、`SUPPORTED_API_VERSIONS=("2.0",)`；旧 API 1–7 与 `requires_app` 不满足 2.0.0 统一返回 `legacy_api_unsupported`。 |
| `packaging.py` | 2.0 确定性 `.bsplugin` 打包（`build_package`）、重开验包（`verify_archive`、`inspect_package`）、安全读取/解压（`read_archive_files`、`extract_archive`）、白名单与禁止依赖校验。 |
| `trust.py` | Ed25519 签名与来源分级：`TRUSTED_PLUGIN_KEYS`、`signature_payload`、`verify_signature`、`verify_file`、`build_signature`、`write_signature_sidecar`、`inspect_package_source`、`describe_source`。 |
| `plugin_store.py` | 安装根 `data_root/plugins` 的唯一读写入口：`PluginStore`、`registry.json`（schema `version: 1`，根锁 `lock` + 原子替换）、不可变内容目录 `installed/<id>/<version>/<digest>/`、`staging/`、内容摘要计算、损坏登记表保留诊断。 |
| `plugin_manager.py` | `PluginManager` 安装事务（验签 → 重开验包 → 依赖检查 → 原子解包 → 登记与激活）、升级与回滚、`set_enabled`、`uninstall`、工程导入、安装位置；`KernelPluginAdminService`（`kernel.plugin_admin` 服务，默认只允许 `builtin.shell` 调用）。 |
| `projects.py` | 可编辑插件工程 `ProjectStore`、`check_project_directory` 静态检查、修订快照 `.revisions`（最多 50 份）、`.index.json`、基线摘要与文件夹导入、目录上限 512 文件 / 64 MiB；`default_project_root()` 读取 `BANDSCOPE_PROJECT_ROOT` 或返回 `%LOCALAPPDATA%\BandScope\plugin-projects`。 |
| `trial.py` | `TrialManager` 窗口内试用：隔离工作副本（`data_root/trials`）、同 ID 实例替换、上一份成功副本回滚；不写正式登记表。 |
| `selftest_runner.py` + `_selftest_child.py` | 插件工程静态检查 + 数值自测 + 离屏 GUI/交互自测统一调度：临时工程副本、`QT_QPA_PLATFORM=offscreen`、Windows Job Object 限额、结构化 `SelfTestReport` 与内容摘要绑定（`content_bound_passed`）。 |
| `policy.py` | `AuthorizationPolicy`：唯一三档授权裁决实现，查 `AUTHORIZATION_MATRIX` 并叠加强制 UI 确认、强制用户选择与离屏自测证据要求。 |
| `provider_policy.py` | `CoreProviderPolicy`、`ProviderConfigStore`（`data_root/kernel/config.json`）：核心服务默认提供者、显式切换校验、隔离联动与回退。 |
| `recovery.py` | `RecoveryManager`：启动哨兵 `boot_sentinel.json`、隔离表 `quarantine.json`、异常摘要与恢复通知，防止故障提供者造成二次启动死循环。 |
| `caller.py` | `caller_scope` / `current_caller_plugin_id`：服务代理与授权判定使用的调用方身份上下文。 |
| `action_access.py` | `kernel.action_access` 核对活跃贡献、作者范围和用户限制，按发起会话、连接、实例和撤权记录校验在途请求。 |

## 随附插件 `bandscope/builtin/`

清单 `product_manifest.json`（`manifest_version: 2`、`contracts_version: "2.0-rc1"`、`target_app_version: "2.3.0"`、`core_services` 默认提供者与 15 个 `bundled_plugins`）声明下列插件；每个插件目录含 `plugin.json`、`entry.py` 与实现模块：

| 插件 ID | 目录 | 职责 |
|---|---|---|
| `builtin.shell` | `shell/` | 主窗口外壳、槽位宿主、设置窗口（`settings_dialog`）、插件管理页（`plugin_manager`）、存储管理页（`storage_page`）、恢复提示条、Toast 与主题。 |
| `builtin.workspace` | `workspace/` | 多数据源工作区、两级空白视图、页面树、按需扩容的视图网格、资源估算（`admission`）、数据源切换与 `core.workspace` 服务。 |
| `builtin.data` | `data/` | 数据源加载、轴分配、体数据模型与 `core.data` / `core.compute` 服务及后台计算调度。 |
| `builtin.canvas` | `canvas/` | 2D/3D 渲染面、原图交互路由、叠加层引擎、体数据事件（`volume_events`）、切片定位与 `core.canvas` 服务、离屏测试面（`test_surfaces`）。 |
| `builtin.updates` | `updates/` | `core.updates` 服务、更新源（GitHub / MatElab）、官方插件目录（`catalog`）、更新侧验签（`trust`）、下载归属和安装回执核对（`downloads`）与更新设置页。 |
| `builtin.display_controls` | `display_controls/` | 数据主页、独立三维场景页（`scene3d_page`），以及相机、显示对象、色阶、不透明度曲线、色带、区间条、时间条与旋转旋钮。 |
| `builtin.denoise` | `denoise/` | 去噪配置/管线与控件、源级共享变换。 |
| `builtin.crop_selection` | `crop_selection/` | 裁剪与框选工具、选区模型/几何与控件。 |
| `builtin.local_enhancement` | `local_enhancement/` | 局部增强状态、控制器与控件。 |
| `builtin.slicing` | `slicing/` | 轴切片、路径切片页面/工具/控件与渲染支持。 |
| `builtin.spectral_analysis` | `spectral_analysis/` | 能谱分析页型、提供者、上下文与导出。 |
| `builtin.calibration` | `calibration/` | 动量与能量定标对话框、二维切片悬浮定标工具（三点动量 / 三线能量、间距与零点浮框）、数据源卡片导出、快照、运行时与注册表。 |
| `builtin.persistence` | `persistence/` | `core.persistence` 服务、Schema 8 配方读写与缺失插件占位页型。 |
| `builtin.export` | `export/` | `core.export` 服务与导出器（表格、出版图、定标数据体、Blender 工程）、导出界面。 |
| `builtin.agent` | `agent/` | Agent 2.0：`core.agent` 服务、对话窗口（`dialog`）、控制器、任务状态与关注度汇总（`task_state`）、统一完成判定（`task_completion`）、写入操作历史与去重恢复（`operation_history`）、内部需求检查（`requirements`）、卡片流程（`card_flow`）、目标验真（`goal_verification`）、工具分发与调用上下文（`tool_dispatch`）、同批只读调度（`read_batch`）、页面和数据冲突（`runtime_conflicts`）、工程草稿与试用冲突（`project_conflict`）、依赖暂停与有界纠错（`recovery`）、模型能力与预设（`model_capabilities`）、models.dev 供应商目录（`provider_catalog`、`_provider_snapshot`）、Chat Completions、Responses 与 Messages 请求（`deepseek`、`wire_protocols`）、工具目录（`tools`）、授权（`auth`）、会话（`sessions`）、Skill（`skills`）、制作工程（`projects`）、自测、一次性计算隔离（`sandbox` / `one_shot`）、本地 MCP（`mcp` / `mcp_bridge`）、浮标与导出。 |

## 外部插件 `plugins/`

4 个官方外部插件均使用 `manifest_version: 2`、`api_version: "2.0"`，新包声明 `action_access` 版本 1 及 `requires_app: ">=2.3.0,<3.0.0"`，可单独打包 `.bsplugin`。

- `flat_band_opacity/`：显示用能量轴不透明度倍率与右侧卡片。
- `integral_demo/`：二维快照后台积分并登记一维曲线结果页。
- `edc_waterfall/`：上下文菜单动作、自定义派生页型 `edc_waterfall:waterfall`、设置页与导出。
- `voxel_swarm_intro/`：订阅体数据事件并在画布叠加层播放粒子入场/过渡/迁移。

## 共享纯库

| 位置 | 职责与主要模块 |
|---|---|
| `bandscope/core/` | 数据模型与纯计算：`analyzer_core`、`source_session`、`axis_assignment`、`axis_mapping`、`axis_units`、`axis_interval`、`interval_binding`、`result_1d`、`data_trans`、`data_scope`、`crop_model`、`page_selections`、`path_slice`、`rotation_geometry`、`display_style`、`display_target`、`opacity_curve`、`local_enhancement`、`drawing_ratio`、`camera_pose`、`view_recipe`、`blender_recipe`、`slice_locator_scene`、`resources`（`resource_path`）。 |
| `bandscope/processing/` | 数值处理：`compute_backends`、`denoise_config`、`denoise_engines`、`display_transfer`、`gpu_display`、`local_enhancement`、`edc`、`edc_operation`、`momentum_calibration`、`energy_calibration`、`path_slice`、`scientific_analysis`、`volume_intro`。 |
| `bandscope/rendering/` | `scene3d` 负责独立场景校验、几何构建、取景、交互渲染与 PNG 输出。数据体渲染与刷新见 `render_core`、`refresh_pipeline`、`path_slice`、`volume_intro`、`slice_locator`、`local_enhancement`、`color_mapping`。 |
| `bandscope/ui/` | 共享控件与纯库：`theme`、`numeric_wheel`、`dual_range_slider`、`opacity_curve_editor`、`frame_overlay`、`surface_style`、`control_layout_utils`、`control_page_base`、`mpl_canvas`、`floating_layer`、`file_dialogs`、`fluent_icon`、`relief_painting`、`groove_painting`、`day_night_switch`、`toast`。 |
| `bandscope/exporting/` | 导出纯库：`publication_models`、`publication_renderers`、`publication_export`、`tabular_export`、`recipe_export`、`calibrated_source`、`curve_renderer`、`curve_presentation`、`orientation_preview`、`illustrator_export`、`plugin_result_figures`、`blender_scene`、`blender_materials`、`blender_volume`、`blender_texts`、`blender_project`、`blender_script`。 |
| `bandscope/app/` | 仅 `__init__.py` 与薄转发 `startup.py`。 |
| `bandscope/app_metadata.py` | 应用名称、版本（`APP_VERSION="2.3.0"`）、发布仓库、MatElab 元信息、构建类型与安装包命名。 |

## 工具、测试、打包与文档目录

| 位置 | 职责 |
|---|---|
| `scripts/release/` | 2.0 发布与插件工具链：`build_plugin.py`、`build_plugin_catalog.py`、`sign_plugin.py`、`generate_plugin_key.py`、`plugin_signing.py`、`publish_matelab.py`、`publish_matelab_driver.py`、`check_release_version.py`、`sign_windows.ps1`。 |
| `scripts/validation/` | 验证脚本目录。`agent_stress/` 包含独立科研判据、真实模型并行测试和插件验收。发布预检用 `verify_v2_plugin_release.py`，冻结包静态检查用 `qa_wave6/qa6/frozen_static_check.py`。其他 2.0 入口包括 `v2_numeric_baseline.py`（科学分析合成数值基线）与 `verify_matelab_release.py`（MatElab 发布只读核对）；其余多数脚本依赖已删除的 1.x 模块，属于 1.x 历史遗留、已失效，去留待维护者确认，清单见 [Wave 5 失效脚本清单](../handoffs/wave5-legacy-scripts.md)。 |
| `scripts/diagnostics/` | 排查工具目录；`agent_session_report.py` 等不依赖已删除模块的工具保留，其余 1.x 遗留脚本同上（未删除、已失效）。 |
| `tests/` | 自动化测试统一放此处并按目录分段：`architecture/`（架构不变量守护）、`kernel/`、`builtin/`、`core/`、`processing/`、`rendering/`、`exporting/`、`ui/`、`integration/`、`plugins/`、`release/`、`support/`（合成数据与隔离辅助）。 |
| `packaging/` | `pyinstaller/ARPES_3dMAP.spec`、`ARPES_3dMAP_gpu.spec`（收集 `bandscope.builtin` / `bandscope.contracts` / `bandscope.kernel` 子模块与随附插件数据，排除外部 `plugins/` 源码）；`windows/BandScope.iss`（默认版本 2.3.0）。 |
| `assets/` | 应用静态资源（图标、界面图片等）。 |
| `docs/` | `architecture/` 架构与地图、`development/` 开发/测试/发布/插件/Agent 说明、`plans/` 当前计划、`handoffs/` 未完成交接、`archive/` 历史归档。 |

## 本机数据目录

安装版交互启动先读取 `%LOCALAPPDATA%\BandScopeStorage\locations.json`。新装默认在可执行文件旁使用 `UserData` 和 `Cache` 两个独立目录。旧版沿用原位置时，用户数据仍可位于 `%LOCALAPPDATA%\BandScope`。源码运行默认使用该旧路径，`--data-root` 或直接构造 `KernelRuntime(data_root=...)` 使用传入位置。未注入独立缓存位置时，缓存位于 `<data_root>/cache`。隔离启动不读写安装版的位置记录。

**用户数据目录 `data_root`**

- `kernel/`：`boot_sentinel.json`、`quarantine.json`、核心提供者覆盖 `config.json`。
- `kernel/action-access.json` 记录按插件、动作核实的旧版权限和安装者设置的上限。助手制作工程和窗口试用副本各自保留内容摘要。
- `plugins/`：安装根；`registry.json`、`installed/<plugin_id>/<version>/<digest>/`、`staging/`、`lock`，以及官方目录缓存 `plugins-index.json`、`.sig`、`.meta`（`catalog_cache_dir()`）。
- `settings/<plugin_id>.json`：插件设置；`plugin-data/<plugin_id>/`：插件 `data_dir`（`builtin.agent` 的会话在其中的 `sessions/` 下）。
- `trials/`：窗口内试用副本；`projects/`：内核插件管理的制作工程根（`PluginStore` 的默认工程根由 `default_project_root()` 给出，可用 `BANDSCOPE_PROJECT_ROOT` 覆盖）。
- `plugin-data/builtin.agent/` 下保存 `sessions/`、`sessions-recovery/`、`projects/` 与 `project_groups.json`。用户 Skill 在 `agent/skills/<id>/SKILL.md`，可用 `BANDSCOPE_AGENT_HOME` 隔离。
- `derived/*.npz` 保存派生实验数据，显式 `derived_root` 优先。`plugin-data/builtin.export/blender_project_index.json` 保存工程索引。外部实验文件、Blender 工程、复现旁车和导出事务的同卷备份留在目标目录。

**缓存与账户记录**

- 缓存目录下的 `tmp/` 保存 MAT 转换、一次性计算等任务的临时工作目录。每项任务的归属记录和占用锁放在该目录旁。`logs/` 保存 Blender 诊断日志，`updates/` 和 `downloads/` 分别保存程序与插件下载任务。官方目录缓存随插件登记表保留在数据目录。
- `%LOCALAPPDATA%\BandScopeStorage\migrations\<id>.sqlite3` 记录迁移清单和校验进度。`%LOCALAPPDATA%\BandScope\installation-receipts\<id>.ini` 保存应用内更新的安装回执。Windows 凭据管理器中的模型密钥不参与目录迁移。
- 旧版 `agent/sessions/`、`plugin-projects/`、`extensions/` 单独辨认，保留原位供核对。已切换的数据目录通过启动验证后，可按迁移记录核对并移除内容仍一致的旧副本。
- 仅开发工作区使用 `.local/data/`、`.local/outputs/`、`.local/logs/` 放实验数据、临时输出和日志，不提交。

## 新内容放置规则

| 内容 | 放置位置 |
|---|---|
| 随附功能插件 | `bandscope/builtin/<id>/`，并在 `bandscope/builtin/product_manifest.json` 登记 |
| 独立外部插件 | `plugins/<id>/`，保持一个插件一个目录 |
| 公共契约变更 | `bandscope/contracts/`（需经集成任务冻结发版） |
| 共享纯库 | `bandscope/{core,processing,rendering,ui,exporting}/`（不导入 `builtin/*` 或 `plugins/*`） |
| 模块自动化测试 | `tests/<对应目录>/`；插件业务测试 `tests/plugins/<id>/` |
| 合成数据构造器与隔离辅助 | `tests/support/` |
| 发版、签名、插件构建脚本 | `scripts/release/` |
| 发布核对与数值基线脚本 | `scripts/validation/`（新增脚本须使用 2.0 模块） |
| 临时问题诊断工具 | `scripts/diagnostics/` |
| PyInstaller / Windows 安装器 | `packaging/pyinstaller/` / `packaging/windows/` |
| 应用静态资源 | `assets/` |
| 正在实施的设计、交接与归档 | `docs/plans/`、`docs/handoffs/`、`docs/archive/<主题>/` |

根目录只保留启动入口 `start.py`；旧根目录兼容导入模块已删除，新代码与文档一律使用 `bandscope.*` 路径。

## 并行工作的接入边界

功能任务可以独立修改所属插件、模块、测试和说明；`bandscope/contracts/`、`bandscope/kernel/`、主窗口外壳、依赖、打包配置与 CI 属于共享接入点，由集成任务统筹。插件通过 `PluginContext` 获取服务与贡献扩展点，不通过修改主窗口注册业务功能；现有契约不足时先约定宿主能力与契约变更，再分头实现。
