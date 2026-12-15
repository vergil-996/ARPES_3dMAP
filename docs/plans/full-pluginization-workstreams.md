# BandScope 2.0 多 Agent 分工、波次依赖、任务书与验收标准

2026-12-15 · 执行手册（面向多 Agent 协作交付） · [总计划](full-pluginization.md) · [契约规范](full-pluginization-contracts.md) · [全量核销矩阵](full-pluginization-inventory.md)

> **本文件直接用于给各个执行 Agent 派发任务。**
> 规则铁律：**每个文件在同一波次内只能有唯一写入者**；跨目录接口修改必须提交给 `R0-Integrator` 统一合入；所有验收必须基于真实运行输出，严禁伪造通过或把未执行项记为已通过。

---

## 0. Gate 0：开工硬前置（执行任何代码改动前必须完成）

1. 当前工作区基线为 `HEAD = 6433d5512ca6`，且包含 [`agent-parallel-sessions.md`](agent-parallel-sessions.md) 的约 50+ 个未提交修改/新增文件。
2. **禁止在脏工作树上并行派发 Agent**。开工前由维护者或 `R0-Integrator` 先执行：
   - 核对 `git status --short`，将并行会话改动整理并提交为一个干净的基线 commit（记为 `<BASELINE_SHA>`），写入 [`full-pluginization.md`](full-pluginization.md) 的状态主记录；
   - 核对基线测试健康并记录基线数值快照（用于 Wave 3 / Wave 6 科学数值等价对比）；
   - 如本机有残留空缓存目录 `plugins/band_reconstruct/`（仅含 `__pycache__`），先清理干净避免污染插件发现测试。

---

## 1. 多 Agent 协作与防冲突规则

1. **认领声明**：每个 Agent 开工第一条输出必须明确写明：`角色 ID`、`起始基线 SHA`、`认领独占目录/文件`、`只读依赖契约`、`验证命令` 与 `交付物`。
2. **独占写入原则**：严禁越界修改非本角色独占目录的文件。需要修改 `bandscope/contracts/`、`bandscope/kernel/` 公共接口、打包配置、CI 或主入口时，向 `R0-Integrator` 提交 **契约变更请求（CCR）**，包含：① 变更签名 ② 输入/输出与错误码 ③ 资源释放归属 ④ 影响的角色列表 ⑤ 最小验证单测。
3. **测试隔离原则**：自动化测试一律使用 `tests/support/` 中的合成数据、临时目录和临时设置；严禁读取 `.local/data/`、真实注册表或已安装用户插件；Windows 离屏测试遵守 `QT_QPA_PLATFORM=offscreen` 且不嵌入原生 Win32 VTK 窗口。
4. **反捷径禁令（所有角色共用）**：
   - 禁止在内核、工作区、画布、持久化、导出框架中新增 `if page_kind == ...` 业务分支；
   - 禁止插件直接导入主窗口、其他插件内部模块或操作原始 VTK actor；
   - 禁止用 mock 模型回复冒充「真实模型联调通过」，或用离屏自动化冒充「人工视觉复核通过」；
   - 禁止在测试失败时靠删断言、放宽错误分支或静默回退来凑绿灯。

---

## 2. 波次依赖关系图（DAG）

```mermaid
flowchart TD
  G0["Gate 0: 固化并行会话改动为干净基线"] --> W0["Wave 0 (R0): 冻结 contracts/ 骨架 + 架构静态守护测试"]
  W0 --> W1K["Wave 1 (R1): bandscope/kernel/ 微内核"]
  W0 --> W1S["Wave 1 (R2): builtin.shell + builtin.updates"]
  W0 --> W1W["Wave 1 (R3): builtin.workspace"]
  W0 --> W1D["Wave 1 (R4): builtin.data (Data+Compute)"]
  W0 --> W1C["Wave 1 (R5): builtin.canvas (2D/3D+Overlay+TestSurface)"]
  W1K & W1S & W1W & W1D & W1C --> M1{"Merge Gate 1 (R0): 垂直切片冒烟 + 崩溃回退演练"}

  M1 --> W2A["Wave 2 (R6A): builtin.display_controls + builtin.denoise"]
  M1 --> W2B["Wave 2 (R6B): builtin.crop_selection"]
  M1 --> W2C["Wave 2 (R6C): builtin.local_enhancement + builtin.slicing"]
  W2A & W2B & W2C --> M2{"Merge Gate 2 (R0): 原图交互全回归 + 去噪下两探针插件"}

  M2 --> W3A["Wave 3 (R7): builtin.spectral_analysis + builtin.calibration"]
  M2 --> W3B["Wave 3 (R8): builtin.persistence (Schema 8) + builtin.export"]
  W3A & W3B --> M3{"Merge Gate 3 (R0): 科学数值等价 + Schema 1-7 迁移 + 缺插件占位"}

  M3 --> W4A["Wave 4 (R9): builtin.agent (2.0 + 离屏交互自测 + 授权统一)"]
  M3 --> W4B["Wave 4 (R10): 重写 4 个官方插件 plugins/* 至 2.0"]
  W4A & W4B --> M4{"Merge Gate 4 (R0): 离线制作闭环 + 4 插件打包验签"}

  M4 --> W5["Wave 5 (R0): 删 refactored_app / 旧 API 1-7 / 根兼容模块; 升 2.0.0; 打包与 CI"]
  W5 --> W6["Wave 6 (R11): 独立黑盒 + 真模型陌生插件 + 崩溃回退 + 冻结包验收"]
```

---

## 3. 十二个角色任务书（可直接复制给对应 AI 执行）

### `R0-Integrator` · 集成与契约总控（贯穿 Wave 0 / 各 Merge Gate / Wave 5）
- **独占写范围**：`bandscope/contracts/**`、`bandscope/builtin/product_manifest.json`、`bandscope/app_metadata.py`、`start.py`、`bandscope/app/refactored_app.py`（拆解与最终删除）、`bandscope/extensions/`（Wave 5 退役清理）、根目录 3 个兼容模块（Wave 5 删除）、`packaging/**`、`.github/workflows/**`、`tests/architecture/**`、`docs/plans/full-pluginization.md`（状态主记录）。
- **核心交付**：
  1. **Wave 0**：依据 [`full-pluginization-contracts.md`](full-pluginization-contracts.md) 创建完整的 `bandscope/contracts/`（含类型标注、Protocol、Dataclass、错误码）与静态守护测试 `tests/architecture/test_pluginization_invariants.py`（AST 检查：① `kernel/` 零导入 `builtin/` 和 `plugins/`；② `contracts/` 非 `ui.py` 零导入 Qt/VTK/Matplotlib；③ 共享纯库零导入 `builtin/` 和 `plugins/`；④ 插件间零跨目录私导；⑤ 通用层零硬编码 `page_kind ==` 业务分派）。
  2. **Merge Gates 1–4**：审核各角色 CCR、合入波次改动、运行跨模块集成与回归检查，维护唯一状态主记录。
  3. **Wave 5**：彻底删除 `refactored_app.py`、旧 API 1–7 宿主机与 3 个根目录兼容模块；升 `APP_VERSION = "2.0.0"`；更新两套 PyInstaller spec（打包 `bandscope/builtin/` 且保留 `assert_no_extension_sources` 严防 `plugins/` 泄漏）、`BandScope.iss`、`tests.yml`、`release.yml` 与全套 `docs/`。
- **验收命令**：`python -m unittest tests.architecture.test_pluginization_invariants -v`；Wave 5 补全量回归 + CPU/NVIDIA PyInstaller 构建与离线首启验证。

---

### `R1-Kernel` · 微内核与插件运行时（Wave 1）
- **独占写范围**：`bandscope/kernel/**`、`tests/kernel/**`。
- **只读依赖**：`bandscope/contracts/**`、旧 `bandscope/extensions/{compat,plugin_manager,plugin_store,projects,packaging,trial,trust}.py`（迁移参考）、旧 `bandscope/agent/policy.py`、`bandscope/app/{qt_bootstrap,startup}.py`。
- **核心交付**：
  1. `bootstrap.py`：保持 `--agent-mcp` 分流、Qt 高 DPI 与插件路径配置先于 `QApplication` 创建、内核引导与最小安全恢复窗口。
  2. `manifest.py` + `compat.py`：Manifest v2 静态解析与校验（不导入 Python 源码）；准确拦截所有 `<2.0.0` 与旧 API 1–7 插件返回 `legacy_api_unsupported`；拒绝外部插件声明 `builtin.*`。
  3. `registry.py` + `lifecycle.py`：DAG 依赖解析、缺依赖/循环依赖诊断、部分激活失败原子回滚、LIFO 逆序释放、带 `instance_token` 的服务代理封口、`export_state`/`restore_state` 热重载迁移。
  4. `provider_policy.py` + `recovery.py`：核心提供者显式切换策略、`boot_sentinel.json` 防启动死循环哨兵、启动崩溃与运行期致命崩溃自动隔离 (`quarantine.json`) 并回退到随附默认提供者。
  5. `trial.py` + `projects.py` + `packaging.py` + `trust.py` + `policy.py`：2.0 确定性 `.bsplugin` 打包（含 `tests/selftest.json` 与 `tests/ui_selftest.py` 白名单）、Ed25519 验签、统一三档授权裁决引擎（强制确认 `INSTALL`/`REPLACE_CORE_PROVIDER`/`CHOICE`；`FIRST_LOAD`/`RELOAD` 在 `auto`/`always` 须绑定通过的离屏自测内容摘要）。
  6. `selftest_runner.py`：离屏子进程（Job Object 限额 + 临时目录 + `QT_QPA_PLATFORM=offscreen` + 合成数据）GUI/交互自测执行器骨架（供 `R5-Canvas` 接入 `OffscreenCanvas3DTestSurface`、`R9-AgentMaker` 调用）。
- **禁止事项**：不得导入 `bandscope/builtin/*` 或 `plugins/*`；不得在发现阶段 `import` 插件源码；不得允许插件或 Agent 修改 `core_providers`。
- **验收标准**：`python -m unittest discover -s tests/kernel -t . -v` 全通，必须覆盖：循环依赖、缺依赖、激活中途抛错回滚、旧实例回调封口、核心提供者启动异常回退、模拟遗留 `boot_sentinel.json` 二次启动自动隔离回退、热重载状态恢复与失败降级重建、旧 API 1–7 拒绝、Ed25519 验签拒绝篡改包、重复打包 SHA-256 确定性。

---

### `R2-Shell` · 外壳界面与更新目录服务（Wave 1）
- **独占写范围**：`bandscope/builtin/shell/**`、`bandscope/builtin/updates/**`、`tests/builtin/test_shell*.py`、`tests/builtin/test_updates*.py`。
- **只读依赖**：`bandscope/contracts/**`、`bandscope/ui/{settings_dialog,day_night_switch,toast,theme,ui_controls}.py`、`bandscope/extensions/{plugin_dialog,plugin_settings_dialog,catalog,upgrade}.py`、`bandscope/updates/**`。
- **核心交付**：
  1. `builtin.shell` 实现 `IShellService`：主窗口骨架、9 大稳定 UI 槽位与全部标准锚点（重点保障 `sidebar.right.cards` 相对锚点 `before`/`after`/`inside_footer`/`inside_header` 排序与动态显隐重排）、命令与快捷键注册表、昼夜主题同步、Toast/非模态恢复提示条。
  2. 设置窗口改为扩展点驱动（`settings.categories`），内置**「插件管理」**（已安装/官方目录/制作工程/条目级设置入口）与**「核心服务提供者」**页签（展示每个 `core.*` 当前激活提供者、备选已安装提供者、显式切换确认框、崩溃隔离状态与一键恢复默认）。
  3. `builtin.updates` 实现 `IUpdateService`：完整保留 GitHub 与 MatElab 更新源及官方插件目录验签缓存逻辑。
- **验收标准**：空插件/仅基础插件下可正常渲染主窗口；外部测试插件向 `anchor:card.denoise` 的 `after`/`before`/`inside_footer` 挂载按钮并随 `VisibilityPredicate` 显隐且停用后零残余控件；设置页可显式切换核心提供者并持久化。

---

### `R3-Workspace` · 多数据源工作区与两级空白视图服务（Wave 1）
- **独占写范围**：`bandscope/builtin/workspace/**`、`tests/builtin/test_workspace*.py`。
- **只读依赖**：`bandscope/contracts/**`、`bandscope/app/{source_workspace,view_integration}.py`、`bandscope/ui/{result_workspace,view_grid,page_tree,source_switcher,view_mime,blank_control_page}.py`、`bandscope/core/source_session.py`。
- **核心交付**：
  1. 实现 `IWorkspaceService`：完整承接多数据源会话切换、页面树拖拽排序与分组、6 格 `ViewGrid`（平铺、拖入建视图、× 关视图不删页、点选聚焦、拖拽换位、单视图放大）。
  2. **原生实现 Level 1 空白视图槽**：`open_empty_view()` 创建 `view_state="empty", page_id=None` 的视口，不进页面树，渲染空槽引导（支持拖入已有页面、槽头选页器绑定、插件 `attach_page_to_view`），满 6 格返回 `view_limit` 不覆盖旧图。
  3. **原生实现 Level 2 自定义页与页面复制**：`create_page(page_kind, ...)` 完全通过 `ext.page_types` 分派（允许 `requires_source=False` 的无数据源页）；`duplicate_page()` 克隆独立页面状态并共享只读数据源；所有操作返回结构化 `WorkspaceReceipt` 严格区分 `page_registered` / `view_opened` / `focused`。
- **禁止事项**：不得硬编码任何业务 `page_kind` 分支（删除保护改读 `PageTypeProvider.is_protected` 或数据源根页标记）。
- **验收标准**：覆盖双数据源切换、满 6 格新建空槽/复制页/后台建页不抢焦点、空视图槽拖入与关闭、自定义无源页创建与删除、关闭视图保留页面、级联删子页。

---

### `R4-DataCompute` · 数据源与计算调度服务（Wave 1）
- **独占写范围**：`bandscope/builtin/data/**`、`bandscope/processing/compute_backends.py`（解除对 `rendering` 反向依赖）、`tests/builtin/test_data_compute*.py`。
- **只读依赖**：`bandscope/contracts/**`、`bandscope/app/{volume_source,volume_results}.py`、`bandscope/core/{analyzer_core,axis_assignment,axis_mapping,axis_units,data_scope,data_trans,drawing_ratio}.py`、`bandscope/ui/{axis_assignment_dialog,drawing_ratio_dialog,file_dialogs}.py`。
- **核心交付**：
  1. `IDataService`：NPZ/MAT 加载、轴分配与重设事务、绘制比例管理、只读快照抓取（强制支持 `scope="displayed_current" | "page_raw" | "source_raw"`，4D 数据显式区分当前单帧/时间区间求和与原始完整扫描序列）、惰性分块读取 `blocks()`（永不切开扫描轴 `T`）、派生体原子另存 NPZ 并打开独立数据源。
  2. `IComputeService`：统一后台任务队列、协作取消、进度回调、超时与 `512 MiB` / `200k` / `12` 曲线 / `4M` 单元格资源预算校验、数据代次与实例封口防迟到写回、CPU/CUDA 调度。
- **验收标准**：覆盖只读数组不可写断言、4D 单帧 vs 时间区间求和 vs 原始全帧三口径对照、非均匀/降序轴与无单位诚实转述（仅时间缺省 `fs`）、超限拒绝、取消与过期代次丢弃。

---

### `R5-Canvas` · 2D/3D 渲染面、原图交互路由与叠加层引擎（Wave 1）
- **独占写范围**：`bandscope/builtin/canvas/**`、`bandscope/rendering/volume_intro.py`（泛化 `ParticleCloud3D`）、`tests/builtin/test_canvas*.py`。
- **只读依赖**：`bandscope/contracts/**`、`bandscope/app/{view_surfaces,view_surfaces_host,slice_locator_integration}.py`、`bandscope/rendering/{render_core,refresh_pipeline,color_mapping,slice_locator}.py`、`bandscope/ui/{canvas_overlay,floating_layer,view_frame_overlay,plot_coordinate_tooltip,axis_title_controller,slice_locator,mpl_canvas}.py`。
- **核心交付**：
  1. `ICanvasService`：管理每视图渲染面，同时宿主内置 1D/2D（`BandScopeFigureCanvas` 分数 DPI、圆角裁剪）、内置 3D（VTK/PyVista 体渲染、输入透明描边浮窗、`AA_DontCreateNativeWidgetSiblings`）以及 **外部插件 `custom_widget` 独立交互页**。
  2. **2D/3D 统一输入路由与相机仲裁**：
     - 2D：`PointerEvent2D` 自动处理 E 轴翻转、Z 轴旋转与逻辑像素半像素容差；
     - 3D：`PointerEvent3D` 提供穿过数据体的 `RaySegment3D`、体素/物理/屏幕三向坐标变换与 `sample_volume_along_ray`；
     - 仲裁：`EventAction.CONSUME` 锁定手势阻止 VTK 相机轨道器旋转，`EventAction.PASS_THROUGH` 放行相机；互斥组抢占、`Esc`、切页、关视图、卸载强制触发 `cancel` 并释放输入权。
  3. **声明式 2D/3D 叠加层引擎**：支持全部 2D/3D 原语（含可拾取手柄 `Handle2D`/`Handle3D`、`Box3D`、`Polyline3D`、`ParticleCloud3D` 逐体素 alpha 揭示通道与 `ext.volume_display_hooks`），按 `owner_plugin_id` 严格隔离与一键彻底清除。
  4. **`OffscreenCanvas3DTestSurface`**：提供无需嵌入 Win32 QVTK 窗口的离屏 3D 射线投影/拾取/叠加层状态机测试面，直接接入 `R1-Kernel` 的 `selftest_runner.py`，使 Windows `QT_QPA_PLATFORM=offscreen` 下可完整验证 3D 原图交互插件！
- **验收标准**：覆盖自定义独立交互页挂载/热重载/销毁、2D 翻转+旋转下拖点精度、3D 射线交点与沿线采样数值精度、工具 `CONSUME`/`PASS_THROUGH` 与相机仲裁、`Esc`/切页/卸载后叠加层零残留、多视图切换无串画布。

---

### `R6A-DisplayDenoise` · 显示控制与去噪插件（Wave 2）
- **独占写范围**：`bandscope/builtin/display_controls/**`、`bandscope/builtin/denoise/**`、`tests/builtin/test_display_controls*.py`、`tests/builtin/test_denoise*.py`。
- **核心交付**：
  1. `builtin.display_controls`：拆出 `builtin:home` 页型与 `anchor:card.camera`、`anchor:card.levels`、`anchor:card.opacity`、`anchor:bottom.axis_interval`、`anchor:bottom.timeline`、`anchor:tool.rotation` 贡献；保持累计直方图、色带截断、不透明度曲线 PCHIP/直线/阶跃、双端区间条中点浮框、实时旋转防旧结果覆盖的全部既有行为。
  2. `builtin.denoise`：注册 `anchor:card.denoise` 卡片（明确暴露 `before`/`after`/`inside_footer` 锚点位置），维护共享源级去噪管线异步计算与 Agent 工具。
- **验收标准**：既有色阶、不透明度曲线、时间区间、实时旋转、去噪回归全绿；外部测试插件挂载到 `anchor:card.denoise` 下方并点击调用 `workspace.open_empty_view()` 与 `workspace.duplicate_page()` 全部通过！

---

### `R6B-CropSelection` · 裁剪与框选插件（Wave 2）
- **独占写范围**：`bandscope/builtin/crop_selection/**`、`tests/builtin/test_crop_selection*.py`。
- **核心交付**：将 2D/3D 单盒裁剪/置空工具与多选区框选工具完全重构为 `ICanvasService` 的 `CanvasToolProvider` + `IOverlayLayer` 插件，保留单盒无编号裁剪、与框选严格互斥、按页独立编号池与删后回收、旋转下几何重放与多次裁剪聚焦语义。
- **禁止事项**：不得调用任何未在 `bandscope/contracts/canvas.py` 声明的画布私有方法。
- **验收标准**：全部既有裁剪/框选/旋转裁剪集成测试迁移至 2.0 架构后 100% 通过。

---

### `R6C-EnhancementSlicing` · 局部增强与切片/路径切片插件（Wave 2）
- **独占写范围**：`bandscope/builtin/local_enhancement/**`、`bandscope/builtin/slicing/**`、`tests/builtin/test_local_enhancement*.py`、`tests/builtin/test_slicing*.py`。
- **核心交付**：
  1. `builtin.local_enhancement`：将 2D/3D 局部增强区域选中、拖动、缩放与 `anchor:card.display_target` 完全迁入公开 `ICanvasService` 3D `Box3D` 叠加层与工具接口；保留背景归一化排除增强区域与异步统计缓存。
  2. `builtin.slicing`：将 2D 折线路径切片（落点、预览、增厚平均、2–64 点、底条）与 XY/XZ/YZ 单向/三向切片迁入公开 `ICanvasService` 工具与 `PageTypeProvider`（`builtin:axis_integral`、`builtin:axis_integral_crop`、`builtin:path_slice`）。
- **验收标准**：用这两项最复杂的真实 2D/3D 内置交互实证 `ICanvasService` 契约足够完备；既有路径切片、轴切片、局部增强、旋转共存回归全绿。

---

### `R7-SpectralCalib` · 能谱分析与动量/能量定标插件（Wave 3）
- **独占写范围**：`bandscope/builtin/spectral_analysis/**`、`bandscope/builtin/calibration/**`、`tests/builtin/test_spectral_analysis*.py`、`tests/builtin/test_calibration*.py`。
- **核心交付**：
  1. `builtin.spectral_analysis`：注册全部一维/二维内置分析页型（`edc_curve`、`slice_dos`、`energy_dos`、`second_derivative`、`curve_comparison_1d`、`log_curve`）以及通用数据结果页型（`builtin:generic_curve`、`builtin:generic_curves`、`builtin:generic_map2d`），挂接 `anchor:ctx.analysis_submenu`（按 `order` 排序：能级 DOS 10.0、二阶导 40.0）、曲线剪贴板与 Agent 工具。
  2. `builtin.calibration`：迁入 Kx/Ky 动量定标与 E1/E2 能量定标对话框、源级几何映射与定标体导出。
- **验收标准**：与 Gate 0 基线对照合成数据数值（`assert_allclose`）、轴标签、单位、翻转、ROI 范围、裁剪/裁空与对数口径 100% 一致。

---

### `R8-PersistenceExport` · 持久化与导出插件（Wave 3）
- **独占写范围**：`bandscope/builtin/persistence/**`、`bandscope/builtin/export/**`、`bandscope/core/view_recipe.py`（Schema 8 扩展）、`tests/builtin/test_persistence*.py`、`tests/builtin/test_export*.py`。
- **核心交付**：
  1. `builtin.persistence`：实现 `IPersistenceService` 与 Recipe Schema 8；保持 Schema 1–7 确定性迁移链；跳过未绑定 Level 1 空视图槽；实现 `MissingPluginPlaceholderView` 并保证缺插件配方**无损原样保留载荷、拒绝静默退化为主页、拒绝错误导出**。
  2. `builtin.export`：实现 `IExportService` 与全部内置导出器（表格 `.csv/.txt/.mat/.npz`、出版图、无弹窗定向 1D/2D 导出、Blender Schema 7–13 工程与多页批量导出）。
- **验收标准**：旧版 Schema 1–7 夹具迁移全通；缺插件配方读取→展示占位→尝试导出返回 `plugin_provider_missing`→重新保存→逐字段比对与原载荷一致→装回插件后完整恢复交互页；画面/出版图/表格三路数值一致；Blender 工程回读与脚本校验通过。

---

### `R9-AgentMaker` · Agent 2.0、制作模式与离屏交互自测接入（Wave 4）
- **独占写范围**：`bandscope/builtin/agent/**`、`tests/builtin/test_agent*.py`。
- **核心交付**：
  1. 将多会话并行 Agent、目标绑定、冲突协调、受限一次性计算与本地 stdio MCP 桥接完整迁入 `builtin.agent`，彻底切断对 `refactored_app` 的依赖，改经 `core.*` 服务与 `ext.agent_tools` 动态工具目录运作。
  2. **插件制作模式升级 2.0**：
     - 实时契约查询工具 `inspect_plugin_contracts`（动态读取 `contracts/`、槽位/锚点表与范例，绝不手工复制漂移文档）；
     - 接入 `test_plugin_interaction` 调用内核 `selftest_runner` 在离屏子进程跑完 `tests/selftest.json` 与 `tests/ui_selftest.py`（含按钮点击、2D/3D 指针交互、视图/叠加层/热重载断言）；
     - 执行统一三档授权（`ask` 询问；`auto`/`always` 须先通过静态检查 + 离屏自测方允许免确认热加载，附 UI 风险条与一键/自动崩溃回滚；`INSTALL` 与 `REPLACE_CORE_PROVIDER` 永不自动批准）。
  3. 同步更新系统提示词与白话文案（支持直接制作空白视图/复制视图/自定义交互页/2D·3D 工具插件，移除旧「软件没有空白视图」阻断守卫）。
- **验收标准**：保留并行会话全部 186+ 项行为不倒退；离线替身跑通「制作 2D/3D 交互插件 → 静态检查 → 离屏 GUI/交互自测 → 主窗试用 → 热重载状态恢复 → 导出/安装边界校验」。

---

### `R10-OfficialPlugins` · 四个官方外部插件 2.0 重写（Wave 4）
- **独占写范围**：`plugins/flat_band_opacity/**`、`plugins/integral_demo/**`、`plugins/edc_waterfall/**`、`plugins/voxel_swarm_intro/**`、`tests/plugins/**`。
- **核心交付**：按 [`full-pluginization-inventory.md`](full-pluginization-inventory.md) §3 彻底重写 4 个插件至 `manifest_version: 2`, `api_version: "2.0"`, `requires_app: ">=2.0.0,<3.0.0"`，全部补齐 `tests/selftest.json` 与 `tests/ui_selftest.py`。
- **验收标准**：4 个插件均可通过 `build_plugin.py` 确定性打包、Ed25519 验签、干净环境安装、离屏交互自测、停用/卸载零残留；其中 `edc_waterfall` 额外验收停用后配方无损占位。

---

### `R11-IndependentQA` · 独立黑盒、真模型与发行验收（Wave 6）
- **独占写范围**：`tests/acceptance/**`、`scripts/validation/verify_v2_*.py`（只写验收用例与报告，**严禁修改任何业务源码**；发现缺陷回退给对应角色修复）。
- **必须逐项执行并独立出报告的 6 大验收包**：

| 验收包 | 测试手段与数据 | 硬性通过条件 |
|---|---|---|
| **QA-1 架构与不变量** | `tests/architecture/test_pluginization_invariants.py` + 仓库检查 | `refactored_app.py` 与旧 API 1–7、3 根兼容模块已删除；AST 依赖零违规；无硬编码 `page_kind` 业务分派。 |
| **QA-2 两项原始探针** | 纯外部插件（独立于主程序编写 + 真实模型制作各跑一次） | ① 去噪下按钮 → 新增 Level 1 空白视图槽（不进页面树、满 6 格 `view_limit`、可拖入绑定、卸载按钮消失）；② 去噪下按钮 → 复制当前视图（独立调色不串原页、共享输入、满 6 格策略准确）。 |
| **QA-3 陌生科研插件真模型闭环** | 真实大模型（`--live`，不预置源码、零修改主程序） | ① **2D 案例**：新建带参数卡片的色散拟合插件，在 2D 原图（开启 E 翻转 + Z 旋转）拖 3 个控制点实时拟合，并打开独立交互结果页展示残差曲线；通过离屏交互自测 + 主窗实跑 + 热重载状态恢复 + 停用后配方占位；② **3D 案例**：在 4D 数据三维体上沿视线射线寻峰（显式校验单帧 vs 时间区间求和不同结果）、绘制 3D 轨迹叠加层、验证拖动不抢相机与 `Esc` 清理、打开独立结果页。 |
| **QA-4 核心提供者替换与自愈** | 外部测试核心提供者插件（正常替代 `core.workspace` + 故意启动崩溃/运行崩溃的 `core.canvas`） | 设置页显式切换成功；插件/Agent 无法静默切提供者；启动异常、原生硬崩溃哨兵 (`boot_sentinel.json`) 与运行期致命异常三种故障均自动隔离故障插件、无死循环回退随附默认版并给出清晰通知。 |
| **QA-5 数值等价、兼容与 4 官方插件** | 合成数据 + `.local/data/WSe2_step.npz`（仅用于手工/原生窗口验收，不进单元测试） | 全部内置分析/导出/配方 Schema 1–7→8/Blender Schema 13 与 Gate 0 基线数值等价；旧 `<2.0.0` `.bsplugin` 稳定被拒；4 个重写官方插件全链路通过。 |
| **QA-6 双构型冻结包与窗口验收** | CPU + NVIDIA PyInstaller 冻结包 + 原生 `QT_QPA_PLATFORM=windows` 窗口脚本 | 零 `plugins/` 源码泄漏；空用户目录断网首启可用；明确区分「自动化离屏通过」「原生窗口脚本通过」「真实模型通过」「待维护者人工视觉复核」，绝不混为一谈。 |

---

## 4. 常用验证命令速查（按波次选用）

```powershell
# 架构不变量静态守护（Wave 0 起每次合入必跑）
python -m unittest tests.architecture.test_pluginization_invariants -v

# 微内核与 2.0 插件运行时（Wave 1+）
python -m unittest discover -s tests/kernel -t . -v

# 随附插件模块测试（Wave 1–4 按角色分段运行，避免单进程长时间 Qt/VTK 累积）
python -m unittest discover -s tests/builtin -t . -v

# 4 个重写官方插件（Wave 4+）
python -m unittest discover -s tests/plugins -t . -v

# 编译与全量回归（Wave 5 合入前，按目录分段或全量）
python -m compileall -q bandscope plugins scripts tests start.py
python -m unittest discover -s tests -t . -v

# CPU 冻结包开发验证构建（不替代 CI 正式签名包）
python -m PyInstaller --noconfirm --workpath .local/build-validation --distpath .local/dist-validation packaging/pyinstaller/ARPES_3dMAP.spec

# 插件打包链路验证
python scripts/validation/verify_plugin_release_flow.py
```

---

## 5. 强制 Agent 交接报告模板（每次交付必须按此格式提交）

```markdown
### 交接报告 · <角色 ID> · <Wave X>
- **工作基线 SHA**：`<git rev-parse --short=12 HEAD>`（开工前已核对干净）
- **认领范围**：`<独占目录/文件>`
- **实际变更文件**：`<git status --short 精简列表，仅限本角色独占范围>`
- **契约变更请求（CCR）**：`无 / 已提交并经 R0 合入 <commit>`
- **核心状态归属与资源释放**：`<谁持有状态、停用/崩溃如何释放>`
- **已执行验证与证据**：
  - 命令 1：`<命令>` → `<通过/失败计数与摘要>`
  - 命令 2：...
- **未执行项及原因**：`<如：原生 Windows 3D 实窗 / GPU CUDA / 人工视觉复核 —— 明确写出原因，绝不写已通过>`
- **已知风险与回退方式**：`<具体风险点 + 可回退提交或开关>`
- **建议下一接手角色**：`<R0-Integrator / 下一波次角色>`
```
