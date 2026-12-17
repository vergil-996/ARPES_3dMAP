# BandScope 2.0 全面插件化架构改造与实施总计划

2026-12-16 · 实施中（Gate 0 已完成；Wave 0 已通过第四轮独立审查，checkpoint 待提交） · [计划索引](README.md) · [模块地图](../architecture/repository-map.md)

> **本计划套件面向多 Agent 并行交付，要求边界绝对明确、契约可机检、验收无歧义。**
> 任何接手本计划的 Agent 必须先读本文与配套三份规范，再按各自认领角色的任务书开工：
> - **唯一状态主记录与总纲（本文）**：[`full-pluginization.md`](full-pluginization.md)
> - **微内核、插件协议 2.0 与核心服务契约**：[`full-pluginization-contracts.md`](full-pluginization-contracts.md)
> - **全量模块与功能核销矩阵（100% 源码映射）**：[`full-pluginization-inventory.md`](full-pluginization-inventory.md)
> - **多 Agent 分工、波次依赖、任务书与验收标准**：[`full-pluginization-workstreams.md`](full-pluginization-workstreams.md)

---

## 1. 背景与根本目标

在 v1.28.0 的分层回调式插件接口（API 1/2/3/5/6/7）下，每新增一类产品能力都必须为它专门发明新的 `PluginHostVn` 方法、能力标记与 `bandscope/app/refactored_app.py`（现已 10,979 行）里的特判接线。结果导致连最基本的组合场景（例如「在去噪卡片下放一个按钮，点击后在左侧新增空白视图或复制当前视图」「用户用自然语言让 Agent 制作带参数卡片、原图 2D/3D 交互和独立交互结果页的新算法插件」）都因宿主接口孤立而无法闭环。

**BandScope 2.0 的根本目标**是借鉴 DeepSeek Harness「一切皆插件（Everything is a Plugin）」的微内核思想，将 BandScope 彻底重构为**微内核 + 统一服务总线与扩展点 + 随附官方插件 + 外部插件**的科研应用平台：

1. **所有产品功能均为插件**：外壳界面、多视图工作区、数据源与计算调度、2D/3D 渲染与输入路由、显示控制、去噪、裁剪与框选、局部增强、切片与路径切片、能谱分析、动量/能量定标、配方持久化、出版/表格/Blender 导出、更新与目录、Agent 与 MCP 全部作为随附插件注册在统一内核上；外部插件与随附插件使用**完全相同的协议与服务接口**。
2. **完整的自定义交互能力**：插件不仅能写数值算法、贡献任意 UI 槽位（卡片/按钮/菜单/设置页），还能在左侧工作区打开**完全自定义的交互式结果页**，并能在现有 **2D 切片图与 3D 体视图原图**上注册自定义交互工具（鼠标/键盘手势、物理坐标与 3D 射线取点、相机仲裁、声明式 2D/3D 叠加层）。
3. **Agent 制作模式真闭环**：用户用自然语言描述未预设过的新科研算法与交互方式，Agent 查阅实时契约生成插件、在**离屏子进程 GUI/交互自测宿主**里完成按钮点击、2D/3D 指针交互与结果断言，再按统一三档策略热加载到主窗口供用户使用。
4. **干净升级 2.0.0**：告别旧 API 1–7 历史包袱与单体主窗口，四个现有官方外部插件全部按 2.0 协议重写并随 v2.0.0 签名发布。

---

## 2. 已锁定的核心产品与架构决策（实施阶段不得擅自变更）

以下 9 项决策已由维护者逐项拍板，所有 Agent 严格遵照执行：

| # | 决策主题 | 锁定结论 |
|---|---|---|
| D1 | 开放程度 | **完整自定义交互插件**：支持算法、UI 槽位与控件、独立交互式结果页、2D 与 3D 原图自定义交互工具。 |
| D2 | 插件化范围 | **直接全面插件化**：非渐进式局部试点，所有现有内置产品功能均迁入统一插件架构，按全量核销矩阵逐项收口，彻底拆解 `refactored_app.py`。 |
| D3 | 原图交互范围 | **2D 与 3D 画布均开放自定义交互**：由画布服务统一提供 2D 物理坐标（含 E 翻转/Z 旋转/非均匀轴）与 3D 视线射线/体素段变换、相机与工具互斥仲裁、声明式 2D/3D 叠加层；显式区分「当前显示页数据（单帧或时间区间求和）」与「原始帧序列」。 |
| D4 | 基础服务替换权限 | **开放全部基础服务给外部插件替换**：工作区、数据与计算、2D/3D 渲染画布、外壳界面、持久化、导出、Agent 等基础服务均可由外部插件注册替代实现；**必须由用户在设置中显式选择提供者**（禁止静默顶替）；启动失败、契约校验失败或运行期致命崩溃时，内核**自动隔离故障提供者并回退到随附默认版**，不陷入启动死循环。 |
| D5 | 版本与旧插件过渡 | **直接升至 `2.0.0`，干净切换新统一协议**：彻底移除旧 API 1/2/3/5/6/7 及根目录 3 个兼容模块（`plugin_api.py`、`theme.py`、`ui_controls.py`）；用新协议重写 4 个官方外部插件（`flat_band_opacity`、`integral_demo`、`edc_waterfall`、`voxel_swarm_intro`）随 2.0.0 重发；旧 `<2.0.0` `.bsplugin` 包由统一兼容判定清晰拦截并提示升级。 |
| D6 | 空白视图语义 | **两级支持**：① 工作区原生支持「未绑定页面的空视图槽（Empty View Slot）」，不进入页面树、不参与配方保存与导出（直至绑定页面），可拖入页面、切页或由插件填充，遵守 6 视图上限；② 插件可注册自定义可持久化页型（含自定义空白画布页）。 |
| D7 | 重载/停用/缺插件恢复 | **数据留存 + 调试热重载状态恢复 + 配方无损占位**：① 标准数据结果（1D 曲线、2D 数值图、另存 NPZ）脱离插件继续可读可导出；② 试用热重载时，若自定义页/工具实现可选版本化 `export_state`/`restore_state`，自动恢复状态，失败则干净重建不崩溃；③ 插件停用/卸载或打开配方缺失提供者时，**原样保留原始配方载荷（无损往返）**并渲染「缺失插件占位页」，严禁静默回退为 `home` 或按错误页型导出。 |
| D8 | Agent 自动验证与授权 | **新增离屏子进程 GUI/交互自测 + 统一三档授权**：制作 Agent 新增隔离的离屏子进程测试宿主，可程序化点击按钮、模拟 2D/3D 交互、检查视图与叠加层清理；统一修复 `policy.py` 与文档的冲突：`ask` 档首次加载与重载必须人工确认，`auto`/`always` 档在静态检查与离屏自测通过后允许免确认热加载到主窗口（附显著风险提示与一键/崩溃自动回滚）；但**正式安装、目录外导出、切换核心基础服务提供者、用户选择题**在所有档位永远强制人工界面确认。 |
| D9 | 基线与文档落盘 | **先固化基线再开工**：本计划落地到 `docs/plans/` 套件；实施开工硬前置（Gate 0）是先将当前工作区未提交的 `agent-parallel-sessions` 改动（位于 `6433d5512ca6` 之上）整理并提交为干净基线，禁止在脏工作树上并行派发多 Agent。 |

---

## 3. 目标分层架构总览

```mermaid
flowchart TB
  Start["start.py (--agent-mcp 分流 / Qt 引导)"] --> Kernel

  subgraph Kernel["1. 常驻微内核 bandscope/kernel/ (零业务逻辑)"]
    Boot["启动顺序与安全模式哨兵"]
    Manifest["Manifest v2 发现与静态预检"]
    Registry["DAG 依赖解析 / ServiceRegistry / ExtensionRegistry / EventBus"]
    ProviderPol["核心服务提供者选择与崩溃回退"]
    Lifecycle["生命周期 / 热重载状态迁移 / Trial / 句柄封口"]
    Trust["Ed25519 验签 / 2.0 兼容判定 / 打包服务 / 统一授权裁决"]
  end

  subgraph Contracts["2. 公共契约层 bandscope/contracts/ (零副作用)"]
    CoreC["纯数据契约 (零 Qt/VTK): Service / Data / Compute / Pointer / Overlay / Recipe / Tool"]
    UIC["界面契约 (ui.py): Slot / Anchor / CustomViewWidget / SettingsPage / Theme"]
  end

  subgraph SharedLibs["3. 共享纯库 (零全局状态、导入不注册菜单/工具)"]
    Libs["bandscope/core (数据结构与几何) · processing (纯算法) · rendering (纯绘制引擎) · ui (可复用基础控件) · exporting (纯格式写出)"]
  end

  subgraph Bundled["4. 产品随附插件 bandscope/builtin/<id>/ (15 个, 离线随安装包交付)"]
    CorePlugins["基础服务插件: shell · workspace · data · canvas · persistence · export · updates · agent"]
    FeaturePlugins["内置功能插件: display_controls · denoise · crop_selection · local_enhancement · slicing · spectral_analysis · calibration"]
  end

  subgraph External["5. 独立外部插件 plugins/<id>/ & 用户目录 (.bsplugin / 制作工程)"]
    OfficialExt["4 个官方插件 (2.0 重写): flat_band_opacity · integral_demo · edc_waterfall · voxel_swarm_intro"]
    UserExt["用户 / Agent 制作插件 (含自定义交互页 / 2D·3D 工具 / 替代核心服务)"]
  end

  Kernel --> Contracts
  Bundled --> Contracts
  Bundled --> SharedLibs
  External --> Contracts
  External --> SharedLibs
```

### 四条不可突破的架构铁律（必须由自动化静态测试在 CI 中强制守护）

1. **单向依赖铁律**：
   - `bandscope/kernel/` 只能导入标准库、基础第三方库（`packaging`、`cryptography`、启动阶段按序导入 Qt）和 `bandscope/contracts/`；**禁止**以任何形式导入 `bandscope/builtin/*`、`plugins/*` 或按具体业务插件 ID/页面名分派。
   - `bandscope/contracts/` 中的纯数据模块禁止导入 `PyQt5`、`vtk`、`pyvista`、`matplotlib`、`siui`；UI 契约严格收敛在 `bandscope/contracts/ui.py`。
   - 共享纯库（`core/`、`processing/`、`rendering/`、`ui/`、`exporting/`）禁止导入 `bandscope/builtin/*` 或 `plugins/*`，且导入时不得产生任何菜单、工具、线程或全局单例副作用。
   - 业务插件之间**禁止**直接导入彼此的内部模块，协作必须经 `ServiceRegistry` / `ExtensionPointRegistry` / `EventBus` 完成。
2. **零业务特判铁律**：
   - 内核、工作区、画布、持久化、导出框架与 Agent 通用调度层中，**禁止**出现 `page_kind == "home"`、`page_kind == "edc_curve"` 等按业务页面类型硬编码的 `if/elif` 分发（配方迁移器处理 schema 1–7 历史静态映射表除外）。
   - 所有页面构造、渲染、重算、序列化、导出、右键菜单与 Agent 工具均通过扩展点注册表动态分派。
3. **内外同权、边界受控铁律**：
   - 随附插件（`bandscope/builtin/`）与外部插件（`plugins/` / `.bsplugin` / 试用工程）实现完全相同的 `BandScopePlugin` 接口与 `PluginManifestV2` 声明。
   - 随附插件随基础安装包离线交付（通过经校验的产品随附清单 `bandscope/builtin/product_manifest.json` 发现，空用户目录离线可用）；**两套 PyInstaller spec 仍保留 `assert_no_extension_sources`，严禁将 `plugins/` 源码混入基础安装包**。
   - 外部插件仍不直接操作主窗口私有属性、不直接接触原始 VTK actor/renderer、不修改实验原始强度数组；替换基础服务的插件通过公开契约被内核托管并在崩溃时回退。
4. **旧架构彻底清退铁律**：
   - Wave 5 结束前，10,979 行的 `bandscope/app/refactored_app.py` 必须彻底拆解并删除（不得保留「新壳套旧神类」的假重构）；旧 API 1–7 宿主机与 3 个根目录兼容模块同步删除。

---

## 4. 分波次推进路线图与里程碑门禁

实施划分为 **7 个波次（Wave 0 – Wave 6）**。每个波次均设硬性 Go/No-Go 门禁，上一波次门禁未通过并合入主干前，下一波次不得开工。

| 波次 | 名称 | 并行参与角色 | 核心交付物 | 强制退出门禁（Go/No-Go） |
|---|---|---|---|---|
| **Wave 0** | 基线固化与契约冻结 | `R0-Integrator` | 提交/固化 `agent-parallel-sessions` 基线；建好 `contracts/` 骨架与 `tests/architecture/test_pluginization_invariants.py` 静态守护测试；冻结 Contracts v2.0-rc1 | 干净 Git 基线 SHA 落盘；全量基线回归记录留档；所有角色签收冻结契约 |
| **Wave 1** | 微内核与五大基础服务联通 | `R1-Kernel`、`R2-Shell`、`R3-Workspace`、`R4-DataCompute`、`R5-Canvas`（5 路并行）→ `R0` 集成 | 微内核（DAG、提供者切换与崩溃回退哨兵、热重载、打包验签 2.0）；`builtin.shell`、`builtin.workspace`（含空视图槽与自定义页宿主）、`builtin.data`、`builtin.canvas`（含 2D/3D 输入路由、射线、相机仲裁、声明式叠加层、离屏测试面）、`builtin.updates` | **垂直切片冒烟全通**：内核启动 → 加载 5 大基础随附插件 → 载入合成 4D 数据 → 展示 3D/2D → 开空视图槽 → 复制视图 → 挂载外部测试自定义交互页 → 模拟核心提供者崩溃自动回退 → 干净退出零残留 |
| **Wave 2** | 显示、去噪与 2D/3D 原图交互工具迁出 | `R6A-DisplayDenoise`、`R6B-CropSelection`、`R6C-EnhancementSlicing`（3 路并行）→ `R0` 集成 | `builtin.display_controls`、`builtin.denoise`（暴露 `anchor:card.denoise`）、`builtin.crop_selection`、`builtin.local_enhancement`、`builtin.slicing`（含 2D 路径切片与 3D 增强框完全走 `ICanvasService` 公开工具与叠加层契约） | 全部裁剪/框选/局部增强/路径切片/实时旋转/去噪既有集成测试迁移并通过；「去噪卡片下加按钮开空白视图/复制视图」两个探针插件以纯外部插件跑通 |
| **Wave 3** | 科研分析、定标、持久化与导出迁出 | `R7-SpectralCalib`、`R8-PersistenceExport`（2 路并行）→ `R0` 集成 | `builtin.spectral_analysis`、`builtin.calibration`、`builtin.persistence`（Schema 8 + Schema 1–7 迁移 + 缺失插件无损占位页）、`builtin.export`（表格/出版图/Blender Schema 13） | 全部 1D/2D/3D 数值等价对比通过；旧 Schema 1–7 配方迁移与缺失插件无损往返通过；Blender Schema 7–13 回读导出通过 |
| **Wave 4** | Agent 2.0、离屏交互自测与 4 个官方插件重写 | `R9-AgentMaker`、`R10-OfficialPlugins`（2 路并行）→ `R0` 集成 | `builtin.agent`（动态工具发现、统一三档授权 + 崩溃回滚、**离屏子进程 GUI/交互自测宿主**、新版 `api_reference` 与提示词）；重写 `flat_band_opacity`、`integral_demo`、`edc_waterfall`、`voxel_swarm_intro` 至 2.0 协议 | 离屏交互自测宿主可跑通按钮点击 + 2D 拖点 + 3D 射线选点 + 热重载恢复断言；4 个重写官方插件打包、验签、安装、运行、卸载全通过；旧 `<2.0.0` 包被准确拦截 |
| **Wave 5** | 单体拆解、旧接口清理、打包与 CI 2.0 | `R0-Integrator` | 彻底删除 `refactored_app.py`、旧 API 1–7 代码、3 个根目录兼容模块；版本号升 `2.0.0`；更新 CPU/NVIDIA PyInstaller spec、Inno Setup、CI workflows 与全部开发文档 | 架构静态守护测试 100% 绿灯；全量回归全通过；CPU 与 NVIDIA 冻结构建成功且零 `plugins/` 源码泄漏；离线干净启动通过 |
| **Wave 6** | 独立黑盒、真实模型与发行验收 | `R11-IndependentQA`（独立验收，不改业务代码） | 两项去噪下按钮探针、两项陌生算法真模型端到端交互插件（2D 拟合 + 3D 射线寻峰）、核心提供者替换与崩溃回退演练、WSe₂ 真实数据数值与实窗验收、冻结包与签名链路验收 | 全部自动化与原生窗口脚本通过；真实模型陌生需求独立通过；人工视觉复核项明确签收或如实列为待办 |

---

> **Agent 测试模型约定（维护者指定，2026-12-16）**：BandScope 应用内 Agent 的测试与验收一律使用 `deepseek-flash`
> （项目内已保存的 DeepSeek API，命令形如 `--live --saved-active --model deepseek-flash`，不得回显密钥）。
> Wave 4 的离线替身测试仍用确定性替身，不得用 mock 冒充真模型；Wave 6 的真实模型验收同样使用 `deepseek-flash`。

## 5. 上线放行标准（Definition of Done）

只有同时满足以下 8 条硬指标，方可宣告 BandScope 2.0 全面插件化完成：

1. **全量核销清零**：[`full-pluginization-inventory.md`](full-pluginization-inventory.md) 中全部既有模块与 32 项能力 100% 归属明确、无遗留双路实现、`refactored_app.py` 与旧 API 1–7 已删除。
2. **静态架构守护全绿**：`tests/architecture/test_pluginization_invariants.py` 零例外通过。
3. **两项原始探针通过**：纯外部插件在 `anchor:card.denoise` 下方注册按钮，分别完成「新增空白视图（Level 1）」与「复制当前视图」，完整通过满 6 格、切源、卸载清理与热重载检查。
4. **陌生需求真模型闭环通过**：未预置源码、未改主程序一行代码的情况下，真实大模型在插件制作模式下独立完成至少 1 个 2D 原图交互+自定义结果页插件与 1 个 3D 视线射线交互+4D 帧范围感知插件，且先通过离屏子进程 GUI/交互自测再在主窗口实跑通过。
5. **核心服务可替换与自愈通过**：至少 1 个外部替代基础服务插件（`core.workspace`）可经设置显式切换工作；故意注入启动崩溃与运行期崩溃的替代提供者（`core.canvas`）均能自动隔离并无死循环回退到随附默认版。
6. **状态与配方无损通过**：调试重载状态恢复、停用保留标准数据、缺插件配方无损占位且禁止错误退化/错误导出全部有实测证据。
7. **科学数值等价与 4 个官方插件通过**：改造前后合成数据与 WSe₂ 真实数据数值在算法容差内一致；4 个重写官方插件走完打包、Ed25519 签名、安装、运行、停用与卸载全链路；旧 `<2.0.0` `.bsplugin` 稳定被拒并给清晰提示。
8. **双构型冻结包通过**：CPU 与 NVIDIA 两个冻结构建均零 `plugins/` 泄漏、断网干净首启可用；自动化、原生 Windows 桌面窗口、真实模型与人工视觉复核四类证据分开归档，不混淆、不虚报。

---

## 6. 唯一状态主记录（实施阶段由 `R0-Integrator` 维护）

| 波次 / 阶段 | 状态 | 责任人 | 基线 / 合入提交 | 验收证据摘要 | 阻塞与未执行项 |
|---|---|---|---|---|---|
| 规划与契约设计 | 已完成（2026-12-15） | 架构规划 | `6433d5512ca6` | 4 份规范文档定稿并登记至 `docs/plans/README.md` | — |
| Gate 0 基线固化 | 已完成（2026-12-16） | `R0-Integrator` | **`8302f03becb3`**（`6433d55` + 86 项并行会话改动：56 改 + 30 新增） | 提交前人工核对（无留档）：`compileall` 通过、差异未含密钥、无其他会话在改该工作区；`plugins/band_reconstruct/`（仅 `__pycache__`）已清理；分段基线回归 11 目录 **4480 项全绿**（日志 `.local/logs/v2-gate0/`）；科学分析合成数值基线 26 项写入 `.local/outputs/v2-baseline/`（`scripts/validation/v2_numeric_baseline.py`，`--compare` 可复核） | `tests/plugins/band_reconstruct/` 同为仅含 `__pycache__` 的残留目录，不在本次授权清理范围；回归与基线提交并行、部分目录在提交后完成，全部在同一工作树内容上运行；数值基线在提交后重新采集以记录基线 SHA |
| Wave 0 契约冻结与静态守护 | 已完成（2026-12-16） | `R0-Integrator` | **`6f717b27d92d`**（Wave 0 checkpoint，第四轮独立审查 PASS） | `bandscope/contracts/` 10 个模块（`2.0-rc1`）、`bandscope/builtin/product_manifest.json`（15 个随附插件全部 `planned`）、`tests/architecture/test_pluginization_invariants.py` 50 项中 47 项通过、3 项按设计跳过（内核目录尚未建立 1 项、Wave 5 严格模式门禁 2 项） | 三轮独立对抗审查均判 FAIL：首轮 2 阻断 + 8 主要（契约缺口与相对导入层级错误），第二轮 2 阻断 + 4 主要（`from .. import X` 未展开、探测器漏别名与查表、缺 `health_check()`），第三轮 1 阻断 + 2 主要（绝对 `from X import Y` 未展开、§8 第 18 条夸大、契约层 Qt 隔离漏判）。三轮意见均已返工；第四轮独立对抗审查判定 **PASS**（无阻断缺陷），其列出的非阻断改进（契约层动态导入漏判、§8 引用错误、通配导入、getattr 形式动态导入）已在提交前修掉 |
| Wave 1 微内核与基础服务 | 已完成（2026-12-16） | `R1`–`R5` + `R0` | **`d7be8e084744`**（Wave 1 checkpoint，第六轮独立审查 PASS） | 五个随附插件交付（自测：内核 79 / 外壳 90 / 工作区 32 / 数据 51 / 画布 56）；跨插件接线完成；垂直切片冒烟 29 项全通过（九步全覆盖，含三种核心提供者崩溃回退、纯契约插件停用零残留与热重载恢复，以及六组越权攻击回归）；`tests/builtin` 229、`tests/kernel` 82、守护 53、数值基线 26 全绿 | Merge Gate 1 三轮独立审查均判 FAIL：首轮 4 阻断 + 5 主要、第二轮 3 阻断（代理泄漏原始注册表、页型回调拿到宿主上下文、工作区停用后残留视图）、第三轮 2 阻断（外壳把宿主上下文与原始服务递给插件、槽位与设置页工厂收到 `ctx=None`），三轮均已返工；第四轮返工完成（§8 第 26 条七条裁定），第四轮独立复审仍判 FAIL（1 阻断：`open_settings()` 把活的设置对话框交给插件，可被替换确认处理器并点按钮切换核心提供者），第五轮返工完成（§8 第 27 条五条裁定 + 24 类插件可见对象的系统排查清单）；第五轮独立复审确认上一轮阻断已修好，但判定 FAIL（2 阻断：非 `kernel.*` 契约事件仍可伪造并触发破坏性处理、`core.data` 非契约破坏性方法可被任意插件调用），第六轮返工完成（§8 第 28 条五条裁定 + 逐方法排查清单），**第六轮独立复审判定 PASS**；遗留加固项见 §8 第 29 条；`healthy=false` 属预期（persistence / export / agent 仍 `planned`） |
| Wave 2 显示/去噪/原图工具 | 已完成（2026-12-16） | `R6A`–`R6C` + `R0` | **`836e699661148`**（Wave 2 checkpoint，第四轮独立审查 PASS） | 五个随附插件交付（显示控制与去噪、裁剪与框选、局部增强、切片）；`update_page_params` / `refresh_view` / `capture_view_snapshot`、`ext.source_transforms` + `SourceTransformProvider`、`capture_view_data(include_source_transforms=)`（§8 第 31–33 条）；门禁四模块 49 项、垂直切片 29 项、两个纯外部去噪探针通过；分段全量回归 14 目录 **5051 项全绿**（`architecture` 3 项设计内跳过，`.local/logs/v2-gate2-round4/`）、数值基线 26 项 OK | Merge Gate 2 四轮独立审查：首轮 FAIL（7 阻断）→ 补 `capture_view_snapshot` 与 `ext.source_transforms`（§8 第 32 条）；第二轮返工后复审 FAIL（BF-1 去噪 pending 回退原始数据、NB-1 分块与数组不一致、NB-2 就地改写页面参数活字典）；第三轮定点修复后复审 FAIL（B1 改参数后再次提交造成二次去噪，最大偏差 0.61）；第四轮返工（§8 第 33 条）后**第四轮独立复审判定 PASS**；7 条非阻断项见 `.local/outputs/wave2_open_items.md` |
| Wave 3 分析/定标/配方/导出 | 已完成（2026-12-16） | `R7`–`R8` + `R4B` + `R0` | **`8af123a88d018`**（Wave 3 checkpoint，第二轮独立审查 PASS） | 四个随附插件交付（能谱分析、定标、配方持久化、导出）+ 数据源界面层（打开数据 / 轴分配 / 绘制比例）；`core.persistence` 与 `core.export` 落地（Schema 8 + 迁移 + 缺插件同名占位页型、4 个导出器、Blender 真实编排与回读）；`builtin.data.load_source` 外壳命令与 §8 第 34–37 条裁定；集成 52 项、`tests/builtin` 451、`tests/kernel` 82、`tests/core` 273、守护 53（3 跳过）、数值基线 26 全绿；分段全量回归 14 目录 **5118 项全绿**（`.local/logs/v2-gate3-round2/`） | Merge Gate 3 两轮独立审查：首轮 FAIL（5 阻断：配方往返视图引用悬空、持久化热重载丢占位页型、选区 ROI EDC 未迁移、内置页型导不出出版图、Blender 编排与 `recipe_export` 为占位）→ 返工 + R0 工作区修正（页型无提供者时 `activate_page` / `attach_page_to_view` / `open_page_in_new_view` 返回 `plugin_provider_missing`）→ **第二轮判定 PASS**（独立探针复现 B1–B5 修复、热重载零残留、清单 15 插件 / 14 implemented 一致）；遗留限制见 `.local/outputs/wave3_open_items.md`（真实 `.blend` 未执行、失败载入的数据源无法回滚、3D 出版图显式拒绝、占位页 owner 归属、3D 二阶导未迁移、定标走派生源等） |
| Wave 4 Agent 2.0 与官方插件 | 已完成（2026-12-16） | `R9`–`R10` + `R9B` + `R5B` + `R0` | **`2b95d3f5c308`**（Wave 4 checkpoint，第二轮独立审查 PASS） | `builtin.agent`（多会话、目标绑定、冲突协调、受限一次性计算、stdio MCP、制作模式 2.0、聊天回合控制器、7 个专用分析工具、富对话界面、统一三档授权）+ 四个官方外部插件重写到 2.0（各带数值与离屏交互自测，`tests/plugins` 新增真实 `run_selftest` 覆盖）+ 画布体渲染事件发布（`canvas.volume_loaded` / `volume_transition` / `volume_migration`，v1 抽样与差集语义）；`builtin.agent` 置 implemented（15 个随附插件全部 implemented）；`build_plugin.py` 按清单版本分流、自测内存限额 2048、内核封口试用门面 `_SealedTrialHost`、旧 1.x 宿主测试改用 1.x 源码夹具、共享文件对话框；分段全量回归 14 目录 **5166 项全绿**（`architecture` 3 项设计内跳过，`.local/logs/v2-gate4-round3/`）、数值基线 26 项 OK | Merge Gate 4 两轮独立审查：首轮 FAIL（3 阻断：官方插件自测与真实画布事件重复、内核注入 `TrialManager` 暴露活的 `KernelRuntime`、插件贡献的 `FIRST_LOAD`/`RELOAD` 工具绕过统一授权）→ 返工 → **第二轮判定 PASS**；遗留限制见 `.local/outputs/wave4_open_items.md`（真实 `deepseek-flash` 未执行、真实 Blender 未执行、旧 Agent 部分细节未逐行迁移需维护者确认退役、R5B 依赖 `bandscope.extensions.volume_intro` 须在 Wave 5 迁走等） |
| Wave 5 清理/打包/CI 2.0 | **已完成**（2026-12-16） | `R0` + `R9C` + 第一轮 `R12S/A/B/C/D1/D2/E1/E2` + 缺口轮 `R12A 返工`/`R15A`/`R15B`/`R15C`/`R16`/`R12B 返工`/`R12D2 返工`/`R17`/`R18` + `R13` + `R14` + `R19`（审查返工） | 待 checkpoint（工作树未提交；基线 `2b95d3f5c308`） | 旧单体与旧接口清退：生产 133 个文件（`bandscope/app` 37、`bandscope/agent` 18、`bandscope/extensions` 20、`bandscope/updates` 7、`bandscope/ui` 业务控件 40、`bandscope/rendering/agent_plot.py`、`bandscope/exporting` 交互模块 7、根目录兼容模块 3）+ 1.x 测试与支撑 251 个 = **384 个文件已删除**（删除前两道复核：剔除 1 条误判、补入 25 个 1.x 夹具、4 个保留支撑件改指 2.0）；`APP_VERSION = "2.0.0"`；启动链路、发布脚本、PyInstaller/Inno/CI 改指 2.0；`R13` 两张白名单清零；`R14` 同步 9 个开发文档；`R19` 补齐应用更新编排（自动检查、更新提示与持久化、安装包下载/校验/启动、设置页忙碌禁用与 MatElab 登录回执，39 项新测试）；台账 197 行（70 保留 + 127 已核销）；失效 1.x 脚本清单 86 个 | 守护严格模式 53 项全绿 **0 跳过**；分段全量回归 11 目录 **2668 项全绿**（`architecture` 严格模式，`.local/logs/v2-gate5/`）；数值基线 26 项 OK；CPU 冻结包 684 MB、零 `plugins/` 泄漏、零 `.bsplugin`、无 CUDA 运行时，断网 + 空数据目录 `--smoke` 首启激活 15 个随附插件（`ok: true` / `healthy: true` / `safe_mode: false`）。Merge Gate 5 两轮独立审查：首轮 **FAIL**（B1 更新编排未接线、B2 门禁证据过期）→ R19 返工 + 证据刷新 + CPU 包排除 CUDA → **第二轮判定 PASS**；5 条非阻断发现记入 §8 第 58 条；真实 `deepseek-flash`、真实 Blender、真实 Illustrator、NVIDIA 构建、安装器构建与人工视觉复核未执行；86 个失效 1.x 脚本去留待维护者确认 |
| Wave 6 独立黑盒与发行验收 | **部分完成**（2026-12-17）：QA-1 / QA-4 / QA-5 / QA-6 与 QA-2（独立外部插件 + 真实模型制作版）通过；**QA-3 未通过**——真实模型（`api.deepseek.com` / `deepseek-flash`）在只含本任务改动的干净树（隔离副本）上两轮重跑：`ping` / `qa2-empty` / `qa2-duplicate` 两轮均通过并热加载，两个 QA-2 产物探针两轮均 32 + 22 项 0 失败；QA-3 的 2D 与 3D 各仅一次 live 通过（2D 第一轮 886 s、16 文件；3D 第二轮 676 s、8 文件），且**都没有通过独立验收**（详见第 68 条） | `R11A` / `R11B` / `R11C` + `R20` / `R21`（返工）+ `R11D` / `R11E`（R0 直接执行；原子代理因我方模型供应方 402 中断） | 待 checkpoint（`be0e4fd` + 本批未提交改动：探针定位修正、裁定 60 注记与裁定 65–68、R11E 脚手架） | QA-1：严格守护 53 项 0 跳过、台账 197（70 保留 + 127 已核销）、384 项删除清单自洽、存活代码零旧导入；QA-4：外部 `core.workspace` 经真实设置页显式切换生效、插件与 Agent 无法静默切提供者、三种故障自动隔离并回退默认提供者；QA-5：数值基线 26 项 + 补充 698 项相关回归全绿、旧 `<2.0.0` 包稳定被拒、4 个官方插件全链路零残留，**插件包签名与验签链路用临时 Ed25519 密钥覆盖**（签名包通过验签、篡改包被拒、签名旧包仍返回 `legacy_api_unsupported`）；QA-6：CPU 684 MB 与 NVIDIA 2165 MB 冻结包静态审计各 17/17（打包泄漏面、清单与仓库逐字节一致、15 个内置插件齐全、PYZ 内零插件模块、CPU 包零 CUDA 运行时）、断网空目录首启（15 插件）与原生窗口通过；WSe₂ 真实数据数值 17 项与实窗 10 项全通过，**但截图证据不构成「3D 体积可见」**（第 66 条）；QA-2 独立外部插件两探针 64 + 71 项全通过；真实模型返工：R20 修掉别名包模块副本根因并加截断续写与参数校验回喂，R21 把单链续写提到 8、每回合总上限 24、校验重试提到 6 并让回执带本会话工程 id（隔离验证 agent 81 项 / 严格守护 53 项 / 数值基线 26 项全绿） | **QA-3 未通过**：2D 第一轮 live 通过但独立验收查出插件绘制缺陷（`QRect.adjusted` 收到 float → `qFatal` 杀死宿主进程），第二轮 live 因单次工具调用超过 8192 输出上限连续截断失败；3D 第一轮 900 s 超时未加载，第二轮 live 通过但独立验收 103 项中 4 项失败（区间视图射线交互空剖面、热重载无叠加层可恢复、卸载后仍报告活动工具；归因已定论为两项宿主缺陷：3D 逻辑视口不跟随控件尺寸、插件工具 owner 归属不回退到扩展点注册表）；两项系统性发现（插件绘制回调异常可杀死宿主进程；自测契约不覆盖真实绘制路径）需另开波次处理，是否提高 `OUTPUT_TOKENS`（8192 为未经确认的默认值）或为工程写入增加分块能力待维护者决定。真实 Blender `.blend` 导出回读、真实 Illustrator `.ai` 转换、安装器（Inno Setup）构建与安装、冻结包内实际 CUDA 计算、**安装包签名与真实发布密钥链路**未执行（本机无签名证书配置）；人工视觉复核未签收（冻结包首启 UI 有效；WSe₂ 实窗 3D 体积不可见，需维护者在真实显示器上确认，见第 66 条）；86 个失效 1.x 脚本去留待维护者确认（问卷超时自动选「先保留」，非维护者显式选择） |

## 7. 下一步

1. ~~Wave 0 独立对抗审查通过后本地提交 checkpoint~~（已完成：`6f717b27d92d`，契约 `2.0-rc1` 冻结）。
2. ~~依据 [`full-pluginization-workstreams.md`](full-pluginization-workstreams.md) 并行派发 Wave 1 的 5 名角色 Agent（`R1-Kernel`、`R2-Shell`、`R3-Workspace`、`R4-DataCompute`、`R5-Canvas`）~~（已完成；checkpoint `d7be8e084744`）。
3. ~~Merge Gate 1：垂直切片端到端冒烟 + 核心提供者崩溃回退演练 + 独立对抗审查~~（已完成；六轮独立审查后第六轮 PASS）。
4. ~~并行派发 Wave 2 的 3 名角色 Agent（`R6A-DisplayDenoise`、`R6B-CropSelection`、`R6C-EnhancementSlicing`）+ R0 集成~~（已完成；checkpoint `836e699661148`）。
5. ~~Merge Gate 2：全量回归 + 独立对抗审查~~（已完成；四轮独立审查后第四轮 PASS，裁定见 §8 第 31–33 条）。
6. ~~依据 [`full-pluginization-workstreams.md`](full-pluginization-workstreams.md) 并行派发 Wave 3 的角色 Agent（`R7-SpectralCalib`、`R8-PersistenceExport`，R0 另补 `R4B-DataUI` 承接数据源界面层）~~（已完成；checkpoint 见 §6）。
7. ~~Merge Gate 3：全部 1D/2D/3D 数值等价对比 + 旧 Schema 1–7 迁移与缺插件无损往返 + Blender 回读 + 独立对抗审查~~（已完成；首轮 FAIL 5 阻断 → 返工 → 第二轮 PASS，裁定见 §8 第 34–37 条）。
8. ~~依据 [`full-pluginization-workstreams.md`](full-pluginization-workstreams.md) 并行派发 Wave 4 的角色 Agent（`R9-AgentMaker`、`R10-OfficialPlugins`，R0 另补 `R9B-AgentParity` 与 `R5B-VolumeEvents`）~~（已完成；checkpoint 见 §6）。
9. ~~Merge Gate 4：离屏交互自测宿主 + 4 个官方插件打包/验签/安装/运行/卸载 + 旧 `<2.0.0` 包准确拦截 + 独立对抗审查~~（已完成；首轮 FAIL 3 阻断 → 返工 → 第二轮 PASS）。
10. ~~Wave 5 前置：`R9C-AgentParity2` 补迁旧 Agent 未逐行迁移能力~~（已完成：7 项全补迁进 `bandscope/builtin/agent/**`，新增 `tests/builtin/test_agent_parity2.py` 15 项；问卷超时自动选定「先补迁再删」，非维护者显式选择，可随时改）。
11. ~~Wave 5 第一轮并行角色~~（已完成）：`R12S` 共享件拆分 + `R12A` 显示控件 / `R12B` 工作区 / `R12C` 画布 / `R12D1` 去噪·增强·切片·裁剪 / `R12D2` 定标·数据·外壳·能谱·持久化 / `R12E1`·`R12E2` 导出。任务书 `.local/outputs/wave5_briefs_v2.md`，模块清单 `.local/outputs/wave5_workpackages.md`，台账 `docs/plans/full-pluginization-writeoff.md`。
12. ~~Wave 5 缺口补齐轮~~（已完成）：`R12A` 返工（底栏区间页面级绑定）、`R15A` 路径切片与轴积分、`R15B` 画布与局部增强（含 3D 渲染质量设置）、`R15C` 导出、`R16` 内核插件存储与管理、`R12B` 返工（恢复自动名称）、`R12D2` 返工（分析结果页改时间区间重算）、`R17` 官方目录安装链路、`R18` 3D 坐标轴与显示控件双向同步；任务书 `.local/outputs/wave5_gap_briefs.md`。
13. ~~`R13` 两张守护白名单清零~~（已完成：`IMPORT_SIDE_EFFECT_ALLOWLIST` 4 条与 `PAGE_KIND_ALLOWLIST` 6 条全部清偿；另补 1.x `shared_energy_csv` 的 2.0 等价）。
14. ~~R0 收口~~（已完成）：`scientific_analysis` 去旧 Agent 依赖；删除前两道复核与 384 项删除；发布脚本改指 2.0；`APP_VERSION = "2.0.0"`；PyInstaller spec / Inno Setup / CI 改 2.0（CPU 包排除 CUDA 运行时）；`R14` 同步 9 个开发文档；严格模式 53 项全绿 0 跳过；本地 CPU 冻结包与断网空用户目录首启通过。
15. ~~Merge Gate 5~~（已完成）：严格模式 53 项全绿 0 跳过 + 197 个源码模块核销清零 + 分段全量回归 11 目录 2668 项全绿 + CPU 冻结包零 `plugins/` 泄漏与断网空用户目录首启 + 独立对抗审查（首轮 FAIL → 返工 → 第二轮 PASS）→ 本地 checkpoint 待提交。
16. Wave 6：`R11-IndependentQA` 独立黑盒与发行验收（QA-1 至 QA-6；应用内 Agent 测试模型用 `deepseek-flash`，真实模型联调）。
17. 待维护者确认：86 个只依赖已删除 1.x 模块的脚本去留（清单 `docs/handoffs/wave5-legacy-scripts.md`；问卷超时自动选「先保留并给清单」，非维护者显式选择）。
18. Merge Gate 5 第二轮复审的 5 条非阻断发现（§8 第 58 条）按记录的后续处理；其中旧 1.x 官方目录缓存误导升级影响评估一项建议在 Wave 6 修。
19. Wave 6 验收收口（2026-12-17）：QA-1 / QA-4 / QA-5 / QA-6 与 QA-2（独立外部插件 + 真实模型制作版）通过；**QA-3 未通过**（两轮真实模型重跑，2D 与 3D 各仅一次 live 通过且均未过独立验收，两项系统性发现与 3D 的 4 项失败归因见第 68 条）；人工视觉复核未签收（第 66 条）；86 个失效 1.x 脚本去留待维护者确认。

---

## 8. R0 裁定记录（Wave 0 · 2026-12-16）

契约冻结为 `2.0-rc1`。以下裁定在实施中生效，如需推翻须按 CCR 流程处理：

1. **清单模型唯一化**：`PluginManifestV2` 的数据结构定义在 `bandscope/contracts/plugin.py`，`bandscope/kernel/manifest.py` 只负责解析与静态校验；打包、目录、Agent 契约自省与架构守护测试一律复用同一模型，避免出现第二份清单定义。
2. **回执错误码细分**：工作区回执使用 `source_not_found` / `page_not_found` / `view_not_found` 三个细分码，不使用契约文档 §4.2 示例里的笼统 `not_found`；成功码为 `ok`。
3. **画布工具激活接口**：`ICanvasService` 增补 `activate_tool` / `deactivate_tool` / `active_tool`。扩展点 `ext.canvas_tools` 只负责注册，互斥组仲裁与输入权归属必须由画布服务统一持有。
4. **随附清单条目状态**：`product_manifest.json` 每个条目带 `status`（`planned` / `in_progress` / `implemented`）。`planned` 不得存在目录，`in_progress` 允许存在未完成目录，`implemented` 必须有合规 `plugin.json`（入口符号、服务声明与自测文件都要核对）；守护测试强制一致。清单暂不含校验和字段（规范 §1 提到「校验和」），待随附插件落地后由 R0 补 `checksum` 与对应校验。
5. **导入零副作用为静态代理**：守护测试禁止模块顶层与类体出现裸调用、循环、with、非导入回退的 try、产生菜单/工具/线程/定时器/注册的构造调用，以及未列入 `PURE_DECORATOR_CALLS` 的装饰器调用。它无法判断任意函数调用是否纯净，也不把纯同步原语（如模块级锁）算作副作用。共享纯库现有 4 处存量登记在 `IMPORT_SIDE_EFFECT_ALLOWLIST`，每条都必须仍然违规（债务还清即须移除），并在 Wave 5 严格模式（`BANDSCOPE_INVARIANTS_STRICT=1`）下清零。
6. **零业务特判的扫描范围与存量**：`page_kind` 检查覆盖通用层与共享纯库（`PAGE_KIND_SCAN_DIRS`），识别比较、成员判断、`match`、按 `page_kind` 索引或 `.get()` 查询字面量字典（含局部字典与内联字典）、引用字面量容器或标量字符串常量、以及由页型表达式赋值得到的别名变量；字段名不叫 `page_kind` 的 `kind` 属性在与已知页型字面量比较时同样判定（含 `match` 分支与标量字符串常量）。共享纯库现有 9 个文件、26 处存量登记在 `PAGE_KIND_ALLOWLIST`（每条带命中数与责任角色，命中数变化即失败）；配方迁移器 `core/view_recipe.py` 以显式文件清单豁免。
7. **插件上下文可读扩展点**：`PluginContext` 增补 `contributions(extension_point)`。分派逻辑必须经它读注册表，插件不得自行维护第二份清单。
8. **外壳结构性区域**：新增扩展点 `ext.shell_regions` 与 `REGION_IDS`（`region.left.pages`、`region.center.views`），由 `builtin.workspace` 贡献页面树面板与视图网格；`IShellService.contribute_region` 负责承载。契约规范 §1 使用的 `SlotSpec` 与 `SlotContribution` 是同一结构的别名。
9. **设置页扩展点**：新增 `ext.settings_pages`，贡献项为 `SettingsPageSpec`（`category` 取 `settings.categories` 槽位下的锚点 ID）。
10. **画布视图挂载**：`ICanvasService` 增补 `attach_view` / `detach_view` / `set_view_focused` / `attached_views`。视图网格经它们向画布要渲染面，画布按 `ext.page_types` 解析页型并宿主视图控制器。
11. **离屏测试面扩展点**：新增 `ext.canvas_test_surfaces` 与 `CanvasTestSurface` / `OffscreenCanvas2DTestSurface` / `OffscreenCanvas3DTestSurface` / `CanvasTestSurfaceProvider`。内核不得导入 `bandscope/builtin/*`，因此自测宿主只能经扩展点取得 2D/3D 测试面；3D 测试面禁止在 `offscreen` 平台嵌入原生 Win32 QVTK 窗口。
12. **分块读取的归属**：按规范 §4.3 原文，分块读取由数据快照自身提供（`DataSnapshot.blocks(axis, size, overlap, cancel)`，经 `block_source` 注入），不在 `IDataService` 上；沿扫描轴 `T` 永不切分。
13. **Agent 工具必须可执行**：`AgentToolContribution` 必须且只能提供 `handler` 或 `command_id` 之一，`to_dict()` 不含 `handler`；否则 Agent 拿到贡献后无法调用。
14. **三档授权矩阵入契约**：规范 §4.6.3 的 10 类 × 3 档完整编码为 `AUTHORIZATION_MATRIX` 与 `authorization_decision()`，守护测试逐格锁定；Agent/MCP 的 JSON 统一使用枚举小写取值。
15. **任务提交必填项**：`IComputeService.submit_task` 的 `owner_plugin_id` 与 `data_generation` 为必填关键字参数（与规范一致），不得给默认值——省略它们会让取消与过期代次守卫失效。
16. **契约层的类型口径**：指针阶段、按键、3D 显示口径、`PageTypeProvider.surface_kind` 与数据抓取/射线采样的 `scope` 都用 `Literal`；`PageTypeProvider` 的 `data` / `cancel` / `ctx` / `export_payload` 用具体类型。契约层除 `ui.py` 外不得导入 PyQt5（`ui.py` 也只允许 PyQt5，不允许 vtk/pyvista/matplotlib/siui），因此 `create_view_controller` 的 `parent_widget` 保持 `Any`（实现方按 QWidget 处理）。
17. **键盘手势范围**：2.0-rc1 只覆盖指针事件与 Esc 等强制取消时机（`FORCED_CANCEL_REASONS`），规范未定义键盘手势扩展点；如需扩展按 CCR 处理。
18. **Wave 5 退役清单**：守护测试的 `LEGACY_FILES` 共 25 条。其中 10 条由测试从核销矩阵解析「退役删除 / 彻底拆解并删除」行强制核对覆盖（3 个根兼容模块、`refactored_app.py` 与 6 个 `extensions/` 旧宿主模块）；其余 15 条（迁入内核或随附插件的模块，含 `qt_bootstrap.py`、`agent/policy.py` 与其余 `extensions/` 模块）由 R0 手工维护，严格模式下同样要求已删除。
19. **数值基线口径**：`scripts/validation/v2_numeric_baseline.py` 只使用 Wave 5 之后仍存在的纯库入口，不依赖 `refactored_app.py`；摘要口径为 `shape + dtype + SHA256(C 连续字节)`，含 uuid 的元数据不进摘要。`fixture.*` 与 `axis_integral.sum` 由脚本自身计算（后者与应用内整页求和同式），其余 23 项来自公开数值入口。`--compare` 校验存储数组与清单摘要一致、逐项比较 `meta`、报告未登记数组。UI 路径的 DOS 与切片积分为 float32 累加，纯库 `measure` 为 float64，Wave 3 比对须按容差而非逐位相等。
20. **Agent 工具扩展点命名**：规范 §4.6.1 与实现统一使用 `agent.tools`；核销矩阵 §2.2、§4 与任务书 R9 里出现的 `ext.agent_tools` 视为同一扩展点的简写，不另设第二个 ID。
21. **核心服务健康自检**：规范 §3.2 要求启动健康态以全部核心服务 `health_check()` 返回 `True` 为准，因此九个核心服务协议（`IShellService` 与 `services.py` 里的八个）都声明 `health_check() -> bool`。
22. **导入副作用探测的口径**：主守卫只跳过 `__name__ == "__main__"` 的分支体，`!=` 形式与守卫的 else 分支照常检查；顶层 `if` 的条件表达式同样按副作用记号检查；记号按标识符分词匹配（`runtime_checkable` 不算 `run`）。
23. **Wave 1 集成接线与 CCR 裁定**：
    - **CCR-1（`ComputeJob` / `ComputeResult` 入契约）暂不采纳**：契约规范 §1 的 `compute.py` 清单不含这两个类型，R4 在 `compute_backends.py` 内的同名定义与 `refresh_pipeline` 鸭子兼容且仓库内无 `isinstance` 依赖；多插件确需共享时再走 CCR 提升。
    - **CCR-2（`IDataService` 扩展面）改为事件接线**：R4 的 `load_source` / 轴重设 / 绘制比例 / 视图与页面绑定等方法保留在具体服务上，不扩冻结协议；跨插件协作一律走事件——新增 `data.source_loaded`、`data.source_unloaded`（工作区据此登记/移除数据源）、`kernel.plugin_deactivated`、`kernel.plugin_reloaded`（外壳据此刷新槽位、画布据此按 owner 清理叠加层与显示钩子）。
    - R5 的 `acquire_overlay_layer(owner_plugin_id=...)` 可选参数与 `release_owner` / `reload_owner_views` / `notify_page_updated` / `refresh_volume_display` 具体方法同样不扩协议，由画布插件订阅内核生命周期事件自行调用。
    - R3 的删除保护用「数据源根页标记 + 可选 `is_protected` 属性」双通道，`PageTypeProvider` 冻结契约未改；`owner_plugin_id` 取提供者可选属性，缺省空串。

24. **Merge Gate 1 独立审查后的裁定（2026-12-16）**：
    - **核心提供者写路径不得进服务注册表**：注册表只暴露只读快照服务 `kernel.provider_status`；写操作走 `kernel.provider_admin`，由内核在服务代理上按**调用方实例**鉴权（仅 `builtin.shell` 可调用，其他插件得到 `not_authorized`）。服务代理不得把非可调用属性原样返回给调用方。
    - **归属身份在平台边界注入**：内核服务代理在跨插件调用期间设置调用方 `plugin_id` 上下文（`bandscope/kernel/caller.py`）；画布在未显式给 owner 时按该上下文归属叠加层与工具；工作区建页时页型归属取内核只读服务 `kernel.extension_owners.contribution_owner(extension_point, item)`。纯契约一致的插件（不声明任何非契约属性）停用后必须零残留。
    - **新增事件 `kernel.plugin_activated`**：工作区据此在画布提供者（重新）激活后重新挂载已绑定视图。
    - **共享通用控件不复制**：`bandscope/ui/{day_night_switch,toast}.py` 按核销矩阵 §2.2 属于保留的共享 UI 控件库，`builtin.shell` 不得保留副本或分叉副本，改为从 `bandscope.ui` 导入。
    - **Wave 5 迁移清单补 UI 业务控件**：守护测试新增 `LEGACY_UI_BUSINESS_MODULES`（核销矩阵 §2.2 标注「分别迁入对应随附插件」的 `bandscope/ui/*` 业务控件），严格模式下要求它们已迁入插件；当前 `builtin.workspace` / `builtin.canvas` 只是包装它们，属 Wave 5 必须完成的迁移。

25. **Merge Gate 1 第二轮审查后的补充裁定（2026-12-16）**：
    - **服务代理不得持有实例属性**：注册表、调用方与服务 ID 全部放进闭包，代理类 `__slots__ = ()`；`__getattr__` 拒绝所有 `_` 开头名字，属性代理与拒绝代理同样处理；`settings_store()` 等返回对象也要带封口与调用方上下文。停用后保留的原始对象必须抛 `StalePluginInstanceError`。
    - **页型与工具回调拿到贡献方自己的 `PluginContext`**：内核在 `kernel.extension_owners` 上提供 `contribution_context(extension_point, item)`，按调用方实例鉴权（仅 `builtin.workspace` 与 `builtin.canvas` 可用）。
    - **插件停用/重载时的视图生命周期归工作区**：工作区订阅内核停用/重载/激活事件，对归属该插件的页面卸载视图并销毁控制器与控件、**保留页面记录**（缺插件占位页由 Wave 3 的 R8 提供）；激活或重载时重新挂载并重建控制器。画布不再自行用旧父控件重挂视图。
    - **外壳不得复制共享控件实现**：`builtin.shell` 的 toast 只能在 `bandscope.ui.toast` 之上做最小扩展（调用 `super()`，不复制实现、不导入下划线私有名字）；外壳同时订阅 `kernel.plugin_activated` 刷新槽位。
26. **Merge Gate 1 第三轮审查后的补充裁定（2026-12-16）**：
    - **所有贡献回调一律拿贡献方自己的 `PluginContext`**：`kernel.extension_owners.contribution_context` 的调用方鉴权扩展到 `builtin.shell`（槽位、区域、设置页、菜单动作工厂）；外壳绝不传 `None` 或自己的 ctx。拿不到贡献方上下文时失败关闭（记警告并跳过该工厂），不得静默回退到宿主上下文。
    - **贡献项不得携带平台服务的绑定方法**：shell / workspace / updates 自己贡献的工厂必须是模块级函数，内部用传入的 ctx 取服务；`ctx.contributions()` 返回的条目因此不含 `__self__`。
    - **`window()` 返回封口门面**：不暴露 `_service` 等内部属性；内核引导改用内部方法或经门面。
    - **未知调用方默认拒绝**：`current_caller_plugin_id() is None` 一律视为越权；内核在调用插件钩子与自身内部路径时显式设置调用方上下文；外壳的 `provider_admin` / `plugin_admin` / `bind_provider_admin` / `bind_plugin_admin` 在服务代理层按调用方实例鉴权。
    - **威胁模型边界**：进程内 Python 无法防御蓄意内省（`__closure__`、`gc` 等）；本项目保证的是「文档化 API 路径上不可越权」，蓄意内省不在防护范围内，其前提是用户只安装可信插件（与 D4「仅限用户在设置页显式切换」一致）。
27. **Merge Gate 1 第四轮审查后的补充裁定（2026-12-16）**：
    - **`open_settings()` 必须返回 `None`**（与冻结契约一致）：不得把设置对话框或页面对象交给调用方；外壳自己的界面与测试改用内部访问器。
    - **`window()` / `ensure_window()` / `show_recovery_notice()` 是内核内部入口**：只允许 `builtin.shell` 与内核内部路径调用，插件调用方得到 `not_authorized`；窗口门面改为显式只读显示白名单，不转发 `close` / `deleteLater` / `setParent` / `window` 等破坏性方法。
    - **特权页面对象不得暴露特权句柄**：提供者设置页的确认处理器由外壳在构造时注入，不提供公开的 `set_confirm_handler`；插件管理后端与更新设置页的特权入口不得出现在插件可见对象上（即使 `kernel.plugin_admin` 尚未注册，也按「一旦注册即会被利用」封口）。
    - **插件不得发布内核保留主题**：`ctx.publish` 对 `kernel.*` 生命周期主题返回 `not_authorized`，这些事件只能由内核发布（第四轮审查实测：伪造 `kernel.plugin_deactivated` 可让工作区卸载受害插件的视图）。
    - **UI 驱动的特权操作不是安全边界**：进程内无法区分「真人点击」与「插件驱动控件」。本项目保证的是——插件**不能通过服务/上下文 API** 执行特权操作（切换核心提供者、安装、目录外导出），特权操作必须经宿主 UI 并弹出人工确认。插件若能触达宿主控件（例如经自己贡献控件的父链遍历），它就能像用户一样驱动 UI；这属于「用户只安装可信插件」前提下的残余风险。真正的强隔离需要把特权操作放进独立进程，属维护者后续决策，不在 Wave 1 范围。
    - **系统排查要求**：每轮返工必须列出插件可通过文档化 API 取得的所有对象，逐个判断是否携带宿主权限或可驱动特权 UI，并给出处置。
28. **Merge Gate 1 第五轮审查后的补充裁定（2026-12-16）**：
    - **事件发布权按命名空间归属**：`kernel.*` 只能由内核发布；`workspace.*` / `data.*` / `shell.*` / `canvas.*` 只能由**当前提供该核心服务的插件**发布；其余插件只能发布自己命名空间（`<plugin_id>.*`）的主题，越权发布返回 `not_authorized`。归属必须按注册表当前提供者动态判定，不得写死 `builtin.*`（D4 允许外部替代提供者）。
    - **外部插件调用核心服务一律契约白名单**：服务代理对非「当前提供者 / 内核」的调用方，只放行冻结契约里声明的方法；任何非契约方法（含 R4 的 `load_source` / `unload_source` / 轴重设 / 绘制比例 / 视图与页面绑定等）一律 `not_authorized`。确需开放的非契约方法必须由 R0 逐条批准并写进本条。
    - **`attach_view` / `detach_view` 只允许当前工作区提供者调用**，返回值收敛为 `PageViewController` 协议形状（不暴露 `host` / `surface` / `controller` / `provider` 等内部属性）。
    - **叠加层归属不得由调用方指定**：`acquire_overlay_layer` 的显式 `owner_plugin_id` 一律以调用方上下文为准（忽略或校验不一致即拒绝），防止冒用他人归属规避停用清理。
    - **归属判定动态化**：`CORE_SERVICE_OWNER_PLUGINS` / `EXTENSION_CONTEXT_ALLOWED_PLUGINS` 改为按注册表当前提供者判定，确保 D4 的外部替代提供者能发布自己的服务事件、调用自己的非契约方法并取得贡献方上下文。
29. **Merge Gate 1 第六轮审查通过后的遗留加固项（不阻塞，Wave 2+ 处理）**：
    - **事件命名空间前缀碰撞**：`publish` 只校验主题是否以 `plugin_id + "."` 开头；ID 为 `builtin` 的外部插件（`validate_plugin_id` 只拒绝 `builtin.` 前缀）可以发布 `builtin.updates.source_changed` 等他人命名空间的主题。当前无实际影响（生产代码只订阅核心服务与 `kernel.*` 事件），加固方案：保留裸 `builtin` ID，或按「最长匹配的活动 plugin_id 必须等于发布者」判定。
    - **`submit_task` 的 `owner_plugin_id` 由调用方自报**：外部插件可把任务归属写成别的插件；`LocalComputeService.seal_owner` 目前没有生产调用方，「实例封口防迟到写回」尚未生效（代次校验已生效）。加固方案：经代理调用时按调用方上下文绑定 owner，并把 `kernel.plugin_deactivated` 接到 `seal_owner`。
    - **冻结契约方法本身是信任边界**：契约白名单意味着任何插件都能调用 `workspace.delete_page` / `close_view` / `switch_source`、`shell.set_theme` / `execute_command`、`canvas.activate_tool` / `set_view_focused`、`data.register_derived_volume`、`compute.submit_task` 等状态变更方法。这符合裁定与冻结协议，但维护者应知道契约面就是信任面。
    - **外壳窗口入口写死 `builtin.shell`**：`window` / `ensure_window` / `show_recovery_notice` 的代理授权只认 `builtin.shell`，D4 的外部替代外壳提供者无法经代理调用（自身直接调用不受影响）。Wave 6 若要验收替代外壳，需改为按当前提供者动态判定。

30. **冒烟「干净退出」的基线口径（2026-12-16）**：`test_08_clean_shutdown_zero_residue` 的线程、定时器与顶层控件基线改在 `setUpClass`（本类第一个用例之前）采集，断言只覆盖本类启动后**新增**的对象。原因是同进程全量回归（`tests/integration` 1434 项）里其他测试模块会遗留活动定时器与顶层控件，进程级绝对断言会被它们触发；单独跑冒烟时没有别的模块，所以此前一直通过。该口径测的仍是「Wave 1 运行时停用后不得新增泄漏」，不是放宽断言。

31. **Merge Gate 2 集成裁定（2026-12-16）**：
    - **补两个契约方法**（Wave 2 三个角色共同暴露的缺口）：`IWorkspaceService.update_page_params(page_id, params, *, recompute=True)`——插件把页面状态写回 `PageRecord.provenance["params"]` 并发布 `workspace.page_updated`；`ICanvasService.refresh_view(view_id)`——页面参数之外的显示状态变化时请求重算重绘。
    - **裁剪参数约定**：裁剪插件产出的子页参数是 `params["crop_regions"]`，元素为 `bandscope.core.crop_model.CropSelection.to_dict()`；**所有渲染来源数据的页型提供者都必须按顺序重放这条链**（经共享纯库 `core.crop_model.apply_crop_regions`，不得跨插件导入裁剪插件内部模块）。`crop_bounds` / `clip_ranges` 仅作为旧参数兼容读取。
    - **局部增强参数约定**：区域状态存 `params["local_enhancement"]`（沿用旧 `state` 形状），页型提供者在构建渲染模型时经共享纯库 `processing.local_enhancement.resolve_display` 应用区域级色阶/透明度重映射；画布契约不新增像素注入通道。
    - **显示态写回**：显示控制插件把色阶、色带、不透明度、相机、旋转、区间写入页面参数并调用 `refresh_view`，页型提供者从页面参数读取后构建渲染模型；未写回页面参数的显示控件等于未迁移。

32. **Merge Gate 2 独立审查后的补充裁定（2026-12-16）**：
    - **补 `ICanvasService.capture_view_snapshot(view_id)`**：返回该视图当前正在呈现的只读快照（已含页型提供者算出的裁剪链、派生页结果与显示元数据）。裁剪/框选/局部增强等原图交互工具**必须**用它构建坐标上下文，不得用 `data.capture_view_data("displayed_current")` 代替——后者在裁剪子页与派生切片页上与实际呈现不一致。
    - **补扩展点 `ext.source_transforms` 与 `SourceTransformProvider`**：源级共享变换（去噪）由插件贡献、数据服务在 `capture_view_data` 返回前按注册顺序应用并把已应用变换 ID 记入快照元数据；变换不得修改原始强度，只能返回新的只读快照。去噪管线必须经这条通道真正作用于渲染，而不是只算不接。
    - **3D 渲染必须消费显示态与局部增强**：`BuiltinSurface3D` 不得只存元数据；色阶、色带、不透明度曲线、相机位姿、旋转与区域级重映射必须真正作用于原生体渲染。
    - **实时旋转语义保持**：主页与直接轴切片按当前角度重建来源体后再提取/积分（法向区间与坐标不变、几何不动而框内数据变化），旋转入口在 3D 上同样可用；页型参数一律经 `update_page_params` 写回。
    - **裁剪链必须跨页型冻结**：切片生成路径页时要把生效的 3D 裁剪链一并冻结进 `path_source`。
    - **贡献句柄必须 `ctx.track()`**：插件经外壳注册命令、贡献槽位等拿到的 `Disposable` 一律纳入上下文追踪，停用后不得残留、热重载后必须能重新注册。
    - **核销矩阵要求的贡献不得缺项**：局部增强需贡献 `anchor:card.display_target`、右键增强菜单与 Agent 工具；切片需贡献 Agent 工具。确需延后的必须在本条显式记录，不得默默省略。

33. **Merge Gate 2 第三轮复审后的补充裁定（2026-12-16）**：
    - **补 `IDataService.capture_view_data(..., *, include_source_transforms: bool = True)`**：源级变换自身的计算输入必须取未变换的原始体。去噪管线 `apply_async()` 传 `include_source_transforms=False`；否则「改参数后再次提交」会把上一次已提交结果当输入，造成二次去噪（第三轮独立复审实测最大偏差 0.61，判定为阻断）。
    - **该参数对所有口径生效**：`source_raw` 与 `displayed_current` / `page_raw` 都按 `include_source_transforms` 决定是否应用 `ext.source_transforms`；传 `False` 时快照元数据不含 `applied_transforms`。
    - **去噪缓存语义不变**：缓存始终是「对原始体单次应用已提交签名」的结果，视图侧按已提交签名替换快照数组（BF-1 修复）；因此输入口径必须与缓存口径一致。
    - **未变换抓取不是通用逃生口**：只有源级变换自身的计算输入可以用 `False`；页型提供者、工具上下文、导出与 Agent 工具一律用默认 `True`，否则会绕过用户已应用的去噪。

34. **Merge Gate 2 收口后、Wave 3 派发前的补充裁定（2026-12-16）**：
    - **缺插件占位页不改契约/内核/工作区/画布**：由 `builtin.persistence` 经现有 `ext.page_types` 动态贡献与缺失 `page_kind` **同名**的占位页型实现，页面记录原样保留原始 `page_kind` / `params` / `provenance`；插件装回时撤掉占位，真实页型自动接管（无页面身份切换）。运行时停用同样补占位（订阅 `kernel.plugin_deactivated` / `kernel.plugin_activated`）。
    - **占位页型只读**：展示缺失插件 ID、原始页型与参数摘要；`export_formats=()`；不得改页面记录或调用写方法。
    - **导出必须拒绝**：页型当前只有占位页型时，`IExportService.export_page` 返回 `plugin_provider_missing`，零静默降级。
    - **重新保存必须无损**：缺插件页面写回读取时保留的原始载荷，不得用占位页型的 `serialize_page` 覆盖。
    - **核销矩阵贡献不得缺项**：Wave 3 必须按 `full-pluginization-inventory.md` 第 11–14 行贡献全部锚点与 Agent 工具（`anchor:tool.edc`、`anchor:tool.slice_dos`、`anchor:ctx.analysis_submenu`、`anchor:ctx.curve_ops`、`anchor:ctx.recipe`、`anchor:tb.export`、`anchor:tb.blender` 等），确需延后的必须显式记录。
    - **旧模块物理迁移归 R0**：核销矩阵的「迁入 `builtin.xxx`」= 在角色独占目录内承接职责；`bandscope/app/**`、`bandscope/exporting/**` 等旧文件的移动、删除与全局导入调整由 R0 在集成阶段统一完成。

35. **Wave 3 派发前补充裁定：定标的落地方式（2026-12-16）**：
    - **定标不新增契约方法，以「定标后派生数据源」落地**：冻结契约的 `IDataService` 只有 `capture_view_data` / `list_axes` / `register_derived_volume` / `health_check`；数据服务里的 `reassign_axes` / `coordinate_candidates` / `reset_axes` / `get_assignment` 等**不是契约方法**，插件经服务代理调用会被默认拒绝（`not_authorized`）。R7 的流程定为：经 `capture_view_data(scope="source_raw")` 取原始体与轴（强度不变）→ 用共享纯库 `processing/momentum_calibration.py` / `processing/energy_calibration.py` 计算定标后坐标与单位（数值口径与 v1 一致）→ 组装 `Volume3D` / `Volume4D` + `NumericVolumeResult` → `data.register_derived_volume(result, activate=…)` 得到**定标后的独立数据源**（原数据源保持不变；派生体载荷会写出各轴坐标与单位并回读）。页面几何按新数据源重建。
    - **同源 in-place core 替换（含页面几何重映射与撤销）记为待办 CCR**：v1 的 `AnalyzerCore.copy_with_*` + `app/source_workspace._install_momentum_calibration` 语义在 2.0 暂不迁移；若维护者要求与 v1 完全一致的同源替换体验，需新增契约方法并由 R0 统一实施（Wave 4/5 评估）。R7 必须在交接报告里写明这一偏差。
    - **定标对话框迁入插件后必须吃快照数据**：`bandscope/ui/momentum_calibration_dialog.py` / `energy_calibration_dialog.py` 依赖 `AnalyzerCore`，插件经契约拿不到 core；R7 在 `bandscope/builtin/calibration/**` 内承接时必须改为从 `DataSnapshot`（`array` + `axes`）取数，保留全部既有交互与数值行为（切片滑条、E1/E2 手柄、目标间距与单位、「仅应用零点」）。
    - **定标后导出**：`exporting/calibrated_source.py` 的 `build_calibrated_source_payload(core)` 需要 `AnalyzerCore`；若无法从快照重建 core，R7 在自己目录内按同一载荷字段写出 NPZ/MAT（与 `tests/exporting/test_calibrated_source.py` 断言的载荷一致），不得改共享库。

36. **Wave 3 派发前补充裁定：数据源加载的契约入口（2026-12-16）**：
    - **不把 `load_source` 提升进冻结契约**（§8 第 23/28 条维持不变：数据服务的 `load_source` / `unload_source` / 轴重设 / 绘制比例等仍是非契约方法，插件经服务代理调用一律 `not_authorized`）。
    - **由 `builtin.data` 注册外壳命令 `builtin.data.load_source`**（handler 形参 `(path, *, display_name=None, activate=True)`，返回 `SourceReceipt`）：插件与 Agent 经契约方法 `shell.execute_command("builtin.data.load_source", path=…)` 加载 NPZ/MAT；命令在数据插件激活时注册，并订阅 `kernel.plugin_activated` / `kernel.plugin_reloaded` 在外壳实例变化后补注册，句柄一律 `ctx.track()`。
    - **回执口径**：`execute_command` 只要 handler 不抛异常就返回 `ok=True`，真实结果在 `CommandReceipt.result`（`SourceReceipt`）里，调用方必须检查 `receipt.result.ok` / `code`。
    - **信任面说明**：命令表是公开面，任何插件都能加载任意路径的数据文件（只读加载，不写用户数据）；若维护者要求收紧，应改为按调用方授权的命令（Wave 4/5 评估）。
    - **「打开数据」界面层归 `R4B-DataUI`**：核销矩阵第 3 行划给 `builtin.data` 的 `ui/file_dialogs.py`、`axis_assignment_dialog.py`、`drawing_ratio_dialog.py` 在 Wave 1 未交付，由补充角色 `R4B-DataUI` 在 Wave 3 补齐（独占 `bandscope/builtin/data/**` 的界面层，不得改服务语义，不得放定标按钮）。

37. **Merge Gate 3 首轮独立审查后的补充裁定（2026-12-16）**：
    - **配方视图引用必须自洽**：Schema 8 保存出的 `views[].page_id` 与 `extra.target_page_id` 必须与同一文档 `pages[].page_id` 处于同一 ID 空间，`validate_recipe_schema8` 必须拒绝悬空引用；往返（load→save→load）必须保住页面集合、视图绑定、slot、缩放与焦点（阻断项 B1）。
    - **持久化插件自身激活/热重载必须重建缺插件占位页型**（阻断项 B2）；`activate_page` 不得在没有任何提供者时报成功。
    - **EDC 与切片积分必须走选区**：单选区生成 `edc_curve`、多选区生成 `curve_comparison_1d`（`x_match_policy="per_curve"`），无选区按旧 `NO_SELECTIONS` 语义报错；`slice_dos` 用盒框并集掩膜；必须复用 `processing/edc.py` 与 `processing/edc_operation.py`（阻断项 B3）。
    - **出版图导出分工**：页型在 `export_formats` 中声明其真正支持的 `png` / `pdf` / `svg` 并经 `export_payload` 用共享纯库产出 figure 载荷（R7 负责 1D/2D 结果页型）；导出服务与无弹窗定向导出必须走页型声明与载荷、不得另起渲染通道，未声明即 `unsupported_format`（R8 负责通路）（阻断项 B4）。
    - **Blender 编排与 `recipe_export` 必须真实承接**：单页/多页/批量导出、工程创建与更新、Schema 7–13 回读与校验要有真实调用链（不依赖 Blender 进程的部分必须可测）；顶栏 Blender 入口必须能打开面板并启动导出；图+配方旁车经契约服务 `core.persistence.save_recipe` 或 `exporting/recipe_export.py` 纯函数承接（阻断项 B5）。真实 `.blend` 生成在本机无 Blender 时如实标注未执行。
    - **Schema 8 保留数据源绝对路径是设计所需**（配方要经 `shell.execute_command("builtin.data.load_source", path=…)` 恢复数据源）；旧 `ViewRecipeDocument.dumps` 只对旧 schema 剥离 `path`。
    - **定标导出载荷字段偏差接受为已知限制**：2.0 定标走快照口径，拿不到 `axis_assignment.coord_keys` 与 `coordinate_candidates`，扫描坐标键按 `scan_kind` 推断为 `time/angle/temperature/scan`，不保留旧文件自定义键名（如 `stage`）；数值与轴单位一致，2.0 加载器可回读。§8 第 35 条最后一条的「与旧测试载荷字段一致」按此口径解释。
    - **导出服务不得吞异常**：`provider.export_payload` 抛出的非契约异常必须映射为显式错误回执，不得静默降级到通用导出器。

38. **Wave 5 范围以维护者附件的 Merge Gate 5 原文为准（2026-12-16）**：门禁 = `test_pluginization_invariants.py` 全严格模式通过 + 197 个源码模块核销清零 + 分段全量回归全绿 + 本地 CPU PyInstaller 开发冻结包构建成功、零 `plugins/` 泄漏且断网空用户目录首启可用 + 独立审查通过。因此严格模式三项（25 个 `LEGACY_FILES` 删除、40 个 `bandscope/ui/*` 业务控件删除、两张白名单清零）都是门禁本体。197 = 基线仓库 `bandscope/` 下除包初始化文件外的全部模块（含 `app_metadata.py`）。
39. **核销台账是状态主记录（2026-12-16）**：`docs/plans/full-pluginization-writeoff.md` 由 `scripts/diagnostics/writeoff_ledger.py` 生成，逐模块给出处置 / 目标 / 责任组 / 机械现状 / 2.0 侧导入方。机械现状（文件是否存在、2.0 是否仍导入）不等于能力等价：迁入类模块必须由责任组在交接里给出 2.0 目标位置与覆盖测试，由 Merge Gate 5 独立审查与 Wave 6 的 QA-1 复核。
40. **跨插件共用件拆到共享库（2026-12-16）**：核销矩阵要求业务控件「迁出后只依赖 `contracts/` 与共享纯库，禁止反向耦合其他插件」。被两个以上随附插件共用的通用控件 / 常量 / 纯函数因此拆到共享库，其余业务部分迁入目标插件：`bandscope/core/camera_pose.py`（相机位姿纯函数）、`bandscope/ui/dual_range_slider.py`（双端滑条）、`bandscope/ui/opacity_curve_editor.py`（不透明度曲线编辑器）、`bandscope/ui/frame_overlay.py`（圆角描边浮窗）、`bandscope/ui/surface_style.py`（视图圆角常量）、`bandscope/rendering/color_mapping.py`（色带名单与默认值）。旧文件仍在守护的退役清单里，Wave 5 收口时删除。
41. **顺序铁律：先迁移、后删除（2026-12-16）**：角色只在独占目录内承接职责并改 2.0 导入，不删除任何旧文件；旧文件与 1.x 测试由 R0 在收口阶段统一删除（沿用 §8 第 34 条最后一条）。
42. **范围外的 1.x 脚本去留待维护者确认（2026-12-16）**：`scripts/` 不在核销矩阵内；只依赖旧宿主 / 旧 Agent / 旧插件宿主的脚本在旧模块删除后失效（初版统计 89 个；按实际删除清单重扫后为 86 个，见第 53 条）。问卷超时自动选定「先保留并给清单，确认后再删」（非维护者显式选择），清单见 `docs/handoffs/wave5-legacy-scripts.md`；发布链路脚本（`scripts/release/*`、`scripts/validation/verify_matelab_release.py`）改指 2.0 模块保留。
43. **缺口补齐轮的判定口径（2026-12-16）**：角色交接里标为「有缺口未补」的 1.x 能力必须补齐，或给出可核对的「2.0 架构替代」论证（写清承接位置与证据）；需要改冻结契约时走 CCR 交 R0。已补齐并有测试：底栏区间页面级绑定、页面分组与页型图标提供者声明、坐标提示 / 轴标题 / 切片定位器迁入画布、定标对话框与计算后端设置页、完整出版图与 Blender 对话框迁入 `builtin.export`。
44. **契约外可选协议（2026-12-16）**：跨插件共用但不改冻结契约（`2.0-rc1`）的能力走「页型提供者的可选协议」——`interval_binding(page, axes, *, kind)`（`bandscope/core/interval_binding.py`）、`slice_locator_scene(page, data)`、`display_target(page)`；协议数据类放共享纯库（零 Qt、导入期零副作用、无 `page_kind` 分派），提供者未实现即视为不支持并安全降级。后续如需正式化再走 CCR。
45. **内核插件存储与管理（2026-12-16）**：核销矩阵要求 `extensions/plugin_manager.py` / `plugin_store.py` 重构迁入内核；`R12D2` 核实 2.0 内核此前既无存储也无 `kernel.plugin_admin`，插件管理页在真实启动下安装 / 启停 / 卸载一律 `plugin_not_loaded`。由 `R16` 在 `bandscope/kernel/` 补齐：安装根 `data_root/plugins`、`registry.json` 原子写、验签与 Manifest v2 校验、旧 `<2.0.0` 包 `legacy_api_unsupported`、启用状态持久化、启动时只激活已启用插件、运行期装 / 启 / 停 / 卸真实生效（走既有激活路径与 `kernel.policy` 授权判定）、服务按调用方实例鉴权仅 `builtin.shell`。
46. **CCR-3 · `IUpdateService.download_official_package`（2026-12-16）**：2.0 的「从官方目录安装」需要先把官方目录条目引用的插件包与签名 sidecar 落盘并校验，再交给 `kernel.plugin_admin` 安装；下载与校验归 `core.updates`，安装归内核。契约 `IUpdateService` 增补 `download_official_package(entry, *, target_dir="") -> Mapping`（返回 `ok` / `code` / `message` / `path` / `signature_path`；失败不留半成品）。信任面：任何插件都能经 `core.updates` 把官方签名包下载到指定目录（只允许 https、核对 SHA-256 与签名）；安装仍由 `kernel.plugin_admin` 按调用方实例鉴权（仅 `builtin.shell`）与 `kernel.policy` 的 INSTALL 强制确认把关。契约版本字符串仍为 `2.0-rc1`，本 CCR 记为 rc1 的增补。
47. **缺口补齐轮结论（2026-12-16）**：第一轮角色交接里逐条标为「有缺口未补」的 1.x 能力已补齐或给出可核对的架构替代论证，补齐项均有 2.0 测试。已补：底栏区间页面级绑定（时间 / 轴）、恢复自动名称、页面分组与页型图标提供者声明、坐标提示 / 轴标题 / 切片定位器、定标对话框与计算后端设置页、完整出版图与 Blender 对话框、导出扩展参数与 Blender 配方宿主流程、路径切片右键菜单 / 节点改名 / 分段显示目标、局部增强新页继承 / 右键命中删除 / 色带复制粘贴 / 与显示控件双向同步、3D 坐标轴显示与轴标题、3D 渲染质量设置、内核插件存储 / 管理 / 同 ID 升级与失败回滚、官方目录安装链路、分析结果页改时间区间重算。
48. **CCR-2（局部增强 ↔ 显示控件）用事件落地，不改契约**：`DisplayControlsService` 订阅 `builtin.local_enhancement.display_style_sync` 维护每页的外部显示目标；选中区域时色阶 / 色带范围 / 强度映射只发带 target 标记的 `style_changed`、不写页面级 `display_style`（背景不变），卡片按外部目标回显；目标切回背景即恢复页面级写入。
49. **CCR-3（像素级色带命中）与 CCR-4（ROI 级去噪）按架构替代**：2.0 画布不渲染逐区域色带，复制 / 粘贴入口改为「右键命中的区域盒体 / 当前显示目标」；去噪在 2.0 是源级（`ext.source_transforms`），局部增强只消费已显示快照，1.x 的「原始 ROI 独立去噪缓存链」不迁。两者如需复刻都要新增契约或画布图元，留作维护者决定。
50. **3D 坐标轴与轴标题（CCR-5）**：画布 3D 面按 `show_3d_axes` 设置（默认开启，右键菜单与「3D 渲染质量」设置页可切换）传 `show_axes` / `core_coords` / `axis_titles` / `data_bounds` / `full_shape` / `spacing`；与 1.x 的差异是开关为全局设置而非逐数据源控制状态；`display_controls` 迁入的 `TimelineBar.switch_axes` 死控件已隐藏。
51. **CCR-3 信任面收紧（2026-12-16）**：`download_official_package` 只允许 `builtin.shell`、内核内部路径与 `builtin.updates` 调用，其余插件经服务代理调用返回 `not_authorized`，避免任意插件借宿主把自选资源写进任意目录。
52. **删除前复核与清单修正（2026-12-16）**：收口删除前用一次性脚本做两道复核（目标存在性、守护 `LEGACY_FILES` 25 条与 `LEGACY_UI_BUSINESS_MODULES` 40 条覆盖、存活侧 AST 导入 + 文本引用扫描、保留支撑件使用者）。据此修正三处：① 剔除误判 `tests/plugins/test_official_plugins_integration.py`（2.0 官方插件集成验收，只在一段合成旧插件源码字符串里出现 `bandscope.extensions.api`）；② 补入 25 个 `tests/extensions/_legacy_plugins/**` 1.x 夹具（`tests/extensions` 整包删除后已无存活方引用，但它们本身导入已删模块）；③ 4 个保留支撑件先改指 2.0 再删——`tests/support/environment.py` → `bandscope.kernel.bootstrap`、`tests/support/blender.py` → `bandscope.builtin.export.blender_jobs`、`tests/support/plugins.py` 精简为签名辅助并改指 `bandscope.kernel.trust`、`tests/support/view_recipe.py` 去掉 `control_window` / `_Plotter` 并用逐字段等价的本地 `_PageSpec` 取代已删的 `AnalysisPageSpec`（`asdict` 记录与 `state_digest` 不变）。最终删除 384 个文件（生产 133 + 测试 251），一条顶层 `rm` 走回收站；另清掉 6 个只剩 `__pycache__` 的已退役包目录，避免 `bandscope.agent` 等变成空命名空间包。
53. **失效脚本清单按实际删除清单重生成（2026-12-16）**：原清单只统计导入旧宿主的脚本（89 个，且包含已改指 2.0 的发布脚本）。按实际删除清单重扫后为 86 个，其中新增「只依赖已删除 1.x 测试 / 支撑件」8 个；发布链路 8 个脚本已改指 2.0，不再失效。清单见 `docs/handoffs/wave5-legacy-scripts.md`，去留仍待维护者确认（沿用第 42 条）。
54. **Wave 1 纵向切片的过期断言随 R16 更新（2026-12-16）**：`tests/integration/test_v2_vertical_slice.py` 里「外壳插件管理安装不存在的包返回 `plugin_not_loaded`」是 R16 接入真实内核插件管理之前的占位契约。R16 后外壳把请求交给内核，内核先校验包路径并返回 `input_unavailable`（该契约由 `tests/kernel/test_plugin_manager.py` 固定），占位后端的 `plugin_not_loaded` 仍由 `tests/builtin/test_shell_settings.py` 固定。断言改为 `input_unavailable`，仍断言失败并固定明确错误码，不弱化断言。
55. **应用更新编排能力补齐（R19，2026-12-16）**：Merge Gate 5 首轮独立审查判定 FAIL，阻断项是旧 `bandscope/updates/update_controller.py` 删除后「启动自动检查 / 更新提示（含插件升级影响）/ 安装包下载校验启动」在 2.0 只剩服务方法与单测、无生产调用方。R19 在 `bandscope/builtin/updates/` 补齐并接线：新增 `controller.py`（激活后延迟 5 秒首检 + 1 小时轮询，`--smoke` 与无 Qt 应用时不启动；更新提示含更新说明与 `evaluate_upgrade` / `format_impact` 的插件影响，提供稍后 / 跳过此版本 / 一周内不再提示，冻结版「下载并安装」、源码版「打开 Release 页面」；下载进度与取消、校验后启动安装器，失败给明确回执）与 `inventory.py`（只读插件清单发现器，不扩大 `kernel.plugin_admin` 授权）；`service.py` 补跳过 / 贪睡持久化、升级影响评估与安装包下载 / 校验 / 启动编排；`settings_page.py` 接入控制器忙碌禁用与 MatElab 未配置账号的登录回执。冻结契约不变。偏差：自动检查失败按「断网静默」要求不再弹旧版失败对话框（旧 3 天贪睡 UI 未复刻，持久化能力保留），手动检查失败仍提示；真实联网下载、真实签名校验与安装器启动未执行（本机无签名证书配置），以替身与注入 verifier / launcher 覆盖。新增 39 项测试。
56. **CPU 冻结包排除 CUDA 运行时（2026-12-16）**：`bandscope/processing/{compute_backends,gpu_display}.py` 只在函数内 guarded `import cupy`，构建机 venv 装了 cupy 时 PyInstaller 静态分析会整包带入 `cupy` / `cupyx` / `cupy_backends` / `nvidia`（实测 `nvidia` 约 1.2 GB，占 1.92 GB 产物的 62%）。CPU spec 的 `Analysis` 增加 `excludes=['cupy','cupyx','cupy_backends','nvidia']`；两处探测均 `except Exception` 回退到 CPU 后端，全仓无模块级 cupy / nvidia 导入。GPU spec 不变。
57. **迁入后被等价取代的模块在台账显式标注（2026-12-16）**：Merge Gate 5 审查发现 5 个迁入目标文件（`bandscope/builtin/agent/{grants,memory,runs,tasks}.py`、`bandscope/builtin/export/direct.py`）已无生产导入方，能力由新实现等价承接（三档授权矩阵与 `kernel.policy`、新 runtime / jobs、`IExportService.export_page`）。为避免「测试只测孤儿模块」造成等价假象，台账生成器新增 `SUPERSEDED_REMARKS`，在对应旧模块行注明「2.0 目标现无生产导入方，保留为兼容与测试辅助」；能力等价以新实现与其测试为准。
58. **Merge Gate 5 第二轮复审的非阻断发现（2026-12-16）**：第二轮独立审查判定 PASS，同时记录 5 条非阻断发现。本波次不改代码（保持「已审查的树 = 提交的树」），按如下处置：① 旧 1.x 官方目录缓存会被升级影响评估直接采用（`bandscope/builtin/updates/service.py` 的 `_catalog_for_upgrade` 回退 `read_cached_catalog`；本机残留 1.x 缓存时 16 个插件全被判「升级后暂停加载」，文案失实但行为保守、默认「稍后」且在线刷新后自愈）——建议 Wave 6 改为只接受 `host_version` 主版本与目标宿主一致的缓存，否则按「目录不可用」处理并补测试；② 总纲 §6 Wave 5 状态行过期——已同批更新；③ `failure_snoozed` / `snooze_failure` 无生产调用方（旧 3 天失败贪睡 UI 未复刻，见第 55 条）——后续接上「3 天内不再提示」或删除死接口；④ 设置页 `_notify` 沿父链找 `_service`，生产宿主无该属性导致 Toast 静默不弹（回执仍由状态行呈现，Wave 4 基线既有）——建议改用设置页宿主显式通知接口；⑤ 手动检查选「稍后」后状态行停在「正在检查更新……」（控件已恢复可用）——建议提示关闭后补一条收尾状态。
59. **Wave 6 验收结论与非阻断发现（2026-12-16）**：`R11` 拆成三个并行验收子角色（`R11A` QA-1/4/5、`R11B` QA-2/3、`R11C` QA-6 与 WSe₂ 实窗），均不改业务代码，验收脚手架落在 `scripts/validation/qa_wave6/{qa145,qa23,qa6}/`。结论：QA-1 / QA-4 / QA-5 / QA-6 通过；QA-2 的独立外部插件两探针通过。记录的非阻断发现：① 单层嵌套布局的旧 `<2.0.0` 包经 `packaging.inspect_package` / `verify_archive` / `extract_archive` 直接调用返回 `manifest_invalid`（缺 plugin.json）而非 `legacy_api_unsupported`——用户安装路径（`PluginManager.install_package`）与发现入口均正确，仅直接调打包 API 做预览 / 诊断的调用方会得到误导性错误码，建议把旧清单识别下沉到打包 API；② `scripts/` 下 86 个 1.x 失效脚本仍引用已删模块（已文档化，去留待维护者确认）；③ 既有 Gate 2 探针测试未覆盖「去噪已应用后再点按钮」与空槽 UI 拖入绑定（本次独立 QA-2 已验证通过，建议后续并入正式用例）；④ NVIDIA 冻结包 stderr 有 CuPy CUDA path 警告，冻结包内实际 GPU 计算未验证；⑤ 冻结包启动瞬间偶发 136×56 瞬态小窗（约 0.1 秒后出现最大化主窗口），需人工确认是否可见闪烁；⑥ `builtin:home` 接受 `slice_info` 等 2D 参数但 3D 渲染面拒绝 `MAP_2D`（仅影响程序化参数组合，建议在页参数归一化时显式拒绝）。
60. **真实模型端点为占位配置（外部阻断，2026-12-16）**：Windows 凭据管理器 `BandScope/Agent/ModelAPI` 下的活动提供者「测试服务」端点为 `http://localhost`（80 端口无监听）、模型 `deepseek-flash`、密钥为占位值，特征与历史探针写入一致。经真实 2.0 Agent 路径（`ProviderStore` → `AgentConfig.settings()` → `ChatController.send()` → `deepseek.stream`）调用全部失败于 `ConnectionRefusedError` / `WinError 10061`。因此 QA-2 的「真实模型制作」版本与 QA-3 的 2D / 3D 陌生插件闭环**未执行**，且按维护者约定**不得用 mock 冒充真模型**。需维护者把活动提供者改为可达的 `deepseek-flash` 服务后重跑 `scripts/validation/qa_wave6/qa23/run_live_qa23.py --case all`；同时要求测试与探针一律使用隔离的 `FakeProviderStore`，不得写入真实凭据管理器。（已解决：2026-12-17 维护者提供可达凭据并配置为活动提供者、删除占位提供者，见第 63 条；其后一度因账户余额不足返回 HTTP 402，维护者充值后恢复，真实模型验收继续。）
61. **裁定 58 ① 的后续修复：缓存目录必须与目标宿主同属一个大版本（2026-12-16）**：升级影响评估在网络或验签失败回退本机缓存目录时，若缓存目录 `host.app_version` 的主版本与目标宿主版本的主版本不同（例如本机残留 1.x 目录缓存、目标为 2.0.0），按「目录不可用」处理并给出明确原因，不再把全部插件误判为「升级后暂停加载」；影响评估随之如实标注「兼容性无法确认」。实现在 `bandscope/builtin/updates/service.py`（`_major_version`、`_foreign_catalog_reason`、`_catalog_for_upgrade(target_version=...)`），`evaluate_plugin_impact` 传入目标版本；新增 2 项测试（1.x 缓存被忽略并归为兼容性无法确认、同代缓存仍可用）。验证：更新相关测试 111 项全绿；严格模式守护 53 项全绿 0 跳过；分段全量回归 11 目录 2670 项全绿 + 数值基线 26 项 OK（`.local/logs/v2-gate5-followup/`）；CPU 冻结包按修复后的源码重建并复验（静态审计、断网空目录首启、原生窗口）。
62. **Agent 制作回合可恢复（Wave 6 真实模型验收返工，2026-12-16）**：真实模型（`https://api.deepseek.com` / `deepseek-flash`）验收首轮暴露两类回合级致命错误——① Agent 作为插件经别名包 `_bandscope_pkg_builtin_agent_*` 加载时，包内绝对导入与相对导入产生两份 `tools` / `recovery` 模块副本，`Tool.validate` 抛出的 `Rejected` 不被 `admit()` 捕获，参数校验错误逃逸成回合级 `invalid_arguments`；② 回复被单次输出上限截断（`finish_reason=length`）时直接以 `incomplete_response` 终止回合。R20 修复：统一包内相对导入（9 个文件）；截断时同回合续写（`MAX_CONTINUATIONS=3`，按截断链计数、正常回复后重置；保留已产出文本与完整工具调用并照常执行，参数不完整的工具调用丢弃且绝不执行；`content_filter` 仍硬拒绝；预算 / 上下文 / 压缩护栏不变）；参数校验失败作为工具结果连同 `next_action` 回喂模型重试（连续 `MAX_VALIDATION_FAILURES=3` 次后终止，未通过校验的调用绝不执行）。新增 `tests/builtin/test_agent_stream_recovery.py` 12 项。验证在只含本任务改动的隔离副本（= 提交 `3d89080` 内容）上完成：Agent 测试 73 项、严格模式守护 53 项 0 跳过、数值基线 26 项、分段全量回归 11 目录 2682 项全绿（`tests/builtin` 首次运行出现一次偶发原生崩溃 0xC0000005，重跑 1306 项全绿）。未改 `OUTPUT_TOKENS`（8192）；R20 建议维护者单独评估是否提高到 16384。
63. **Wave 6 真实模型验收与 R21 加固（2026-12-16 / 17）**：维护者提供可达凭据后，配置 `https://api.deepseek.com` / `deepseek-flash` 提供者并删除历史探针写入的占位提供者。在只含本任务改动的隔离副本（= 提交 `3d89080` 内容）上重跑 `run_live_qa23.py --case all`：`ping` 通过、`qa2-duplicate` 通过、`qa2-empty` 失败（模型连续 4 次发出不合规 `test_plugin_interaction` 调用，撞上 R20 的「连续 3 次」上限）、`qa3-2d` / `qa3-3d` 失败（单个截断链超过「续写 3 次」上限）。R21 加固：单链续写 3→8、新增每回合续写总上限 24、校验重试 3→6；校验回执补充工具必填字段摘要与**本会话内**的当前工程 id（`controller._active_project_id` + `recovery.admit(context=...)`，不读其他会话）；扩充 `tests/builtin/test_agent_stream_recovery.py`。隔离验证：agent 81 项、严格守护 53 项 0 跳过、数值基线 26 项全绿。加固后重跑：`qa2-empty` 与 `qa2-duplicate` 均通过（各 6 文件、热加载成功）；`qa3-2d` 仍以 `incomplete_response` 结束——R21 判定为**单次工具调用本身超过 8192 输出上限**（最后连续 8 次截断回复都未产生可执行调用），提高续写次数无法解决，需维护者决定是否提高 `OUTPUT_TOKENS`（当前 8192，为未经确认的默认值）或为工程写入增加分块能力。随后维护者提供的 DeepSeek 密钥返回 **HTTP 402（余额不足）**，真实模型验收再次被外部条件阻断。
64. **R11D 补验收：真实模型产出的两个 QA-2 插件通过（2026-12-17）**：原 R11D 子代理因我方模型供应方 402 未能执行，改由 R0 在隔离副本（= 提交 `4615182` 内容）直接验收。既有探针脚本 `run_qa2_external.py` 依赖探针插件自埋的点击回执，模型插件没有这层埋点，直接复用会在取回执时中断，因此新增基于可观察效果的验收脚本 `scripts/validation/qa_wave6/qa23b/run_qa2_model.py`（离屏、合成 4D、临时数据根、真实源级去噪已应用）。结果：`qa23.model_empty_view` 21 项检查 0 失败、`qa23.model_duplicate_view` 22 项检查 0 失败——覆盖按钮贡献在 `anchor:card.denoise` 之后；点击后新增 Level 1 空白视图槽（`view_state=empty`、`page_id=None`、页面列表不变）/ 复制当前视图（新增页与视图、新视图绑定新页、两页 `capture_view_data` 共享只读输入）；填满 6 格后的 `view_limit` 策略（空白视图插件不新增视图且页面不变；复制视图插件登记页面但不新开视图）；停用插件后按钮与槽位贡献消失而去噪卡片保留。两个插件的自带自测此前已单独跑过并通过。**未执行**：空白视图槽的拖入绑定（需要 QDropEvent 模拟，本轮未做）。
65. **R11D 探针定位修正与本轮新产物复验（2026-12-17）**：裁定 64 记录的「空白视图槽拖入绑定未执行」已补齐；同时修正探针的一处过强假设——同一提示词的多次产出对按钮 `objectName` 取名各不相同（主树 12/16 产物 `qa23_model_empty_view_button`、本轮隔离副本产物 `qa23_model_empty_view_open_button`，而探针硬编码 `qa23_model_empty_view_add_button`），导致探针在 `button_found` 上失败而插件行为本身正确。`scripts/validation/qa_wave6/qa23b/run_qa2_model.py` 改为经槽位宿主 `widgets_for_item(item_id)` 定位贡献项内文案等于需求规定值（「新增空白视图」/「复制当前视图」）的 `QPushButton`，停用后的零残留检查同步改为按文案全窗口扫描；行为断言一条未减，`button_found` 由「存在」收紧为「恰好一个且文案符合需求」。维护者充值后重跑真实模型全套用例（隔离副本 = 提交 `be0e4fd` 内容 + 本任务脚本）：`ping` 与 `qa2-empty` 通过（`qa2-empty` 366 s、6 个文件、热加载成功），对其新产物重跑探针 **32 项 0 失败**，其中包含此前未验证的拖入绑定 11 项（`drop_target_resolves_to_empty_view`、`drop_event_accepted`、`drag_binds_page_to_empty_view`、`bound_view_state_updated`、`guide_removed_after_bind` 等）。上一轮 `qa3-2d` / `qa3-3d` 的报告与会话快照已备份到 `.local/outputs/wave6-b-prev/`，供本轮重跑覆盖后比对。同一探针在干净宿主代码上对 12/16 的旧产物（`objectName=qa23_model_empty_view_button`、`item_id=qa23.model_empty_view:open_empty_view_button`，与本轮产物均不同）同样 32 项 0 失败，说明定位方式不依赖产物实现细节。本轮 `qa2-duplicate` 产物（592 s、6 个文件、`test_plugin_interaction` 通过后 `load_project` 成功）探针 22 项 0 失败；两个 QA-2 模型插件均通过。只读排查（提交态，隔离副本）进一步收窄了原因：世界坐标按每轴约 200 世界单位归一化、相机默认视距 300 与体积网格同一坐标系，不是坐标不匹配；逐体素入场揭示（`render_core.VolumeReveal`）由官方插件 `voxel_swarm_intro` 订阅 `canvas.volume_loaded` 驱动，而本次实窗验收只激活 15 个内置插件、未加载该插件，因此也不是「揭示进度卡住」；剩余可能为不透明度传递（`opac_mode` / `levels_params` / `opacity_unit_distance`）在该数据上给出近零不透明度、裁剪范围，或体积 actor 未加入——需一次 alpha 通道 / 像素级实测才能定论，本轮未执行。
66. **WSe₂ 实窗截图不构成「3D 体积可见」的证据（2026-12-17，视觉复核前置发现）**：R11C 的 WSe₂ 实窗验收 10 项自动检查全通过（`.local/outputs/wave6-c/wse2-native/report.json`），但其核对的是 `canvas.capture_view_snapshot` 的数据数组（与原始帧 / 独立 float32 求和 `max_abs_diff = 0.0`）、`render_error` 为空与原生 VTK 后端，**不核对画面像素**。实际截图（`frame12_window_native.png`、`frame12_vtk_plotter.png`、`timesum_vtk_plotter.png`）里两个页面的 3D 视图都只有坐标线框与色标（0–61 / 0–243），**没有可见体积**；`plotter.screenshot()` 能抓到 VTK 线框与色标，说明 GL 场景被抓到了，缺的是体积本身。抓图前已 `wait_view_snapshot` + `pump(6.0 s)`，截图时机过早的可能性较低。另有两条证据口径：① 该实窗验收于 2026-12-16 12:31 跑在**主工作树**（含其他任务并行未提交改动，其中包含 `bandscope/builtin/canvas/surfaces.py`、`bandscope/rendering/render_core.py` 等渲染相关文件），不是「只含本任务改动」的隔离副本，空白体积可能与那些改动有关；② 今天 CPU 冻结包复验的 `native_window_screen.png` 截到的是前台的一个 PDF 阅读器而非 BandScope（屏幕抓取被用户窗口遮挡），该文件作废，首启证据以 `native_window_printwindow.png` 为准（UI 正确：标题栏、工具条、工作区与空态提示；但右上角没有 WSe₂ 窗口里那排 Agent / Blender / 导出 / 设置按钮，可能与「无数据源」状态有关，待确认）。因此「WSe₂ 实窗」与「3D 体积可见」在人工视觉复核签收前**不得**记为已确认；建议后续在只含本任务改动的隔离副本上用真实数据重跑 `scripts/validation/qa_wave6/qa6/wse2_real_data_acceptance.py`，并补一项像素级可见性断言（非背景像素占比），使这类缺口能被自动捕获。
67. **R11E：QA-3 模型产物补验收脚手架（2026-12-17，已就绪并同步进主树）**：新增 `scripts/validation/qa_wave6/qa23c/`（主驱动 `run_qa3_model.py` + 辅助模块 `_qa3c_common.py` / `_qa3c_main_window.py` / `_qa3c_placeholder.py`，约 117 处检查点；目前在隔离副本内，收口时同步进主树）。资格门要求聚合 `live-report.json` 与单用例 `report.json` 同时满足「完成 / `final_state=idle` / 无错误 / 未超时 / 已热加载 / 工程目录含 `plugin.json` 与 `entry.py`」，不合格即记录并停止、**不触碰模型产物**；合格时按三段验收：① 离屏自测（`bandscope.kernel.selftest_runner.run_selftest`，静态 / 数值 / 交互 / 总体）；② 占位往返（保存配方 → 插件缺失 → 只读占位页 → 导出被拒 → 无损重存）；③ 原生窗口子进程（`QT_QPA_PLATFORM=windows`；2D：参数卡片、3 控制点拖拽与物理坐标映射（E 翻转 / Z 旋转）、实时拟合与插件自有叠加层、结果页；3D：单帧 vs 时间区间求和双口径差异、3D 轨迹叠加层、拖动不抢相机、Esc 清理、结果页；两例均含热重载状态恢复）。R0 审阅后要求补齐「卸载清理」阶段（QA-3 提示词要求覆盖而脚手架原缺）：新增 `perform_unload_cleanup`——停用调用、实例为空、槽位贡献消失而去噪卡片保留、按钮消失、画布工具注销且不可再激活、插件叠加层清除、页型提供者移除、已开结果页按宿主策略、卸载后无法新建该页型、重入无异常无副作用、服务 / 贡献 / 订阅 / 叠加层零残留，宿主暴露卸载 API 时再走卸载阶段（返回 `plugin_not_loaded` 时明确记为「不适用」并写明原因）；未知 API 一律 fail-closed，不静默通过。子代理于 15:49–15:55 用**自建 scratch 假插件**（`qa23c-scratch/dummy3d`）试跑通过（占位 29/29、原生窗口 52/52，平台确为 `windows`），该试跑只验证脚手架本身可用，**不构成模型产物的验收结论**；正式验收待真实模型重跑结束、聚合报告含两个 QA-3 条目后执行。
68. **QA-3 真实模型验收：两轮结果与两项系统性发现（2026-12-17）**：维护者充值后，在只含本任务改动的隔离副本（= 提交 `be0e4fd` 内容 + 本任务脚本）上重跑 `run_live_qa23.py --case all --timeout 900`（第一轮 15:38–16:24）：`ping`、`qa2-empty`（366 s、6 文件）、`qa2-duplicate`（592 s、6 文件）、`qa3-2d`（886 s、16 文件、129 次请求中 7 次被 8192 输出上限截断但均被续写救回）通过并热加载；`qa3-3d` 在 900.015 s 超时（`timed_out=true`、`active_instance_loaded=false`、13 文件），未完成热加载。R11E 独立补验收（`scripts/validation/qa_wave6/qa23c/`：资格门 + 离屏自测 / 占位往返 / 原生窗口三段 + 卸载清理 15 项）结论：**2D 资格门通过、模型自带自测 5/5 通过，但占位与主窗两个子进程均以 0xC0000409 崩溃**——根因是模型插件 `ui_widgets.py:77` 的 `ResidualPlot.paintEvent` 把 float `pad=28.0` 传给 `QRect.adjusted()`，PyQt5 在 Qt 虚函数内抛 `TypeError` 触发 `qFatal` 中止进程（崩溃前建视图、激活工具、3 点拖拽与 6 个叠加层均成功；直接调用该 `paintEvent` 可复现同一 `TypeError`）；**3D 资格门不通过**（超时 + 未加载），未执行三段验收。由此记录两项系统性发现（均属业务代码，Wave 6 不改）：① **插件在 Qt 绘制回调里的未捕获异常会直接杀死宿主进程**（PyQt5 默认 `qFatal`）——宿主自身知道这个机制并对自家控件做了防护（`ui/frame_overlay.py`、`ui/floating_layer.py`、`exporting/publication_export.py` 的注释都点明「未捕获异常会被 PyQt 转成 qFatal 中止进程」，`ui/theme.py` 等处有 `sip.isdeleted` 守卫），但对**插件提供的控件**没有通用防护；② **自测契约不覆盖真实绘制路径**——`TestHarnessDriver`（`contracts/agent.py:208`）只提供加载数据 / 找控件 / 点击 / 设值 / 派发 2D·3D 指针 / 读工作区与叠加层 / 热重载 / 卸载，没有触发真实绘制的接口；模型自测因此**主动选择规避**（其自测文件注明「不实例化 QWidget（会 qFatal 中止子进程）」），等于把绘制路径排除在自测之外，结果是绘制缺陷能通过全部自测与热加载却在上屏时崩溃，「自测通过才允许热加载」的门槛对此给出假信心。按目标约定做了一次有界重跑（同提示词、同 900 s 条件、不辅导；第二轮 16:31–17:04）：`ping`、`qa2-empty`（457 s、6 文件、零截断）、`qa2-duplicate`（510 s、7 文件、4 次截断均救回）、`qa3-3d`（676 s、8 文件、8 次截断均救回，自测通过后热加载）通过；`qa3-2d` 再次以 `incomplete_response` 失败（318 s、21 次请求中 11 次截断、5 文件、未加载）。第二轮两个 QA-2 新产物探针 32 + 22 项 0 失败。QA-3 补验收（第二轮）：2D 资格门不通过（live 失败）；3D 资格门通过并执行——离屏自测 5/5、占位往返 30/30 通过，原生主窗 68 项中 4 项失败（总计 103 项 / 4 失败）：① `interval_ray_overlay_3d_present` 与 ② `host_profiles_differ_single_vs_interval`——「时间区间求和」视图上工具已贡献、已激活、激活按钮可用，但射线采样返回空剖面（宿主侧采样 0 个样本）、零叠加层，而单帧视图的 7 个叠加层与插件自测的双口径差异检查均通过；③ `hot_reload_overlays_restored`——热重载回执 `ok`、`state_restored=true`、插件状态前后一致，但重载前已无插件叠加层（该插件在工具被抢占时清空叠加层），恢复项无从判定；④ `unload_canvas_tool_not_activatable`——停用后单帧视图仍报告活动工具（`active_tool=RayPeakTool`），而工具提供者已注销、叠加层已清空。①②④ 的归因已定论为**宿主缺陷**（非模型插件缺陷）：① **3D 逻辑视口从不跟随控件尺寸**——`BuiltinSurface3D` 构造时固定 `VolumeGeometry(viewport_size=(800.0, 600.0))`（`builtin/canvas/surfaces.py:1459/1467`），原生表面没有 `resizeEvent` / `set_viewport_size` 同步路径（只有离屏测试面 `test_surfaces.py:311` 提供），指针事件的本地坐标直接进 `geometry.pick_ray`（`surfaces.py:1629-1631`）不做控件像素→逻辑视口换算；控件 357×508 时体积中心（逻辑约 400,300）在 x 方向够不着，缩到 357×212 时控件内没有任何点能穿过体积，探针静默退回中心点（`_qa3c_common.find_viewport_point` 末尾 `return primary`），于是区间视图拿到一条穿不过体积的射线——无剖面、零叠加层，宿主侧 `pick_3d_ray` + `sample_volume_along_ray` 也返回 0 样本。逐步复现证据：基线时两个视图各采样 64 样本；工具激活后视图 A 的交互成功画出 7 个叠加层；此后控件缩小，视图 B 的取点变为 `(178.5, 106.0)` 且 `ray_entry=false`。这同时意味着 3D 叠加层的屏幕坐标（`map_world_to_display` 用同一逻辑视口）在真实窗口里会与渲染位置错位。② **插件工具的 owner 归属不回退到扩展点注册表**——内核把 owner 记在 `ContributionRecord.owner_plugin_id`（`kernel/registry.py:48-52`），契约不要求贡献项自带该属性，而 `activate_tool` 的解析顺序是 `provider.owner_plugin_id` → `tool.owner_plugin_id` → 调用方插件 id → 路由旧值（`builtin/canvas/service.py:1442-1447`），没有按记录反查；于是由非插件调用方（外部脚本或宿主自身 UI 路径）激活的工具归属不到插件，`release_owner`（`service.py:1650+`，经 `EVENT_KERNEL_PLUGIN_DEACTIVATED` → `entry.py:117` 触发）匹配不上，插件停用后工具仍留在视图上（本轮即 `active_tool=RayPeakTool` 残留）。③ 是①的连带后果（重载前已无叠加层）。两项都属业务代码，Wave 6 不改；探针未改任何断言，仅记录 `find_viewport_point` 静默回退这一可改进点。两轮合计：QA-3 的 2D 与 3D 各有且仅有一次 live 通过，且**都没有通过独立验收**，因此 Wave 6 门禁的「真实模型陌生需求独立通过」**未达成**。
69. **1.x 业务功能恢复任务：第 1 阶段（版本对照与差异清单）完成（2026-12-17）**：以 v1.28.0（`5c32e19`）为基准做双向核对，产出主差异清单 [`full-pluginization-parity-findings.md`](full-pluginization-parity-findings.md)（274 项：待修 173 / 已一致 62 / 需决策 3 / 有意保留 24 / 未核实 12；待修按阶段归属：阶段 2 15、阶段 3 56、阶段 4 31、阶段 5 70、阶段 6 1），六个分片保留在 `.local/outputs/parity/phase1/G1..G6.md`（未提交）。基线事实：`compileall` 通过；严格模式架构守护 53 项 OK；`tests/builtin` 单进程在主工作树与干净 HEAD 副本（`.local/iso/head-clean`）上**都**以 0xC0000005 原生崩溃，属既有偶发问题而非未提交改动引入，后续一律按模块分段回归。**对第 66 条的证据修正**：该条「3D 体积不可见」的全部截图都取自 BandScope 被其他应用窗口遮挡的机器状态，Windows 对完全被遮挡的窗口停止重绘，`window.grab()` / `PrintWindow` / 窗口 DC `BitBlt` 因此都只能拿到陈旧画面（本次实测三种抓取一致显示视图格仍是空态提示，而 `GetWindowRect`/`IsWindowVisible` 显示 3D 窗口位置与可见性完全正常）。因此「视图格内看不见体积」**未证实**，不得据此立项；已确证的是干净 HEAD 的 VTK 缓冲里体积确实未取景（首帧未 `reset_camera`），而工作区未提交改动已使其正确取景（`.local/outputs/parity/diag3d-main/plotter.png`）。可见性与时延的正式结论必须在 BandScope 处于前台时复测（已向维护者询问测量窗口安排）。改动前快照：`.local/iso/before-parity-20261217`（含未提交的 1.x 外观恢复改动），供改动前基线测量随时复跑。
