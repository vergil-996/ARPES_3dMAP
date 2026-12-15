# BandScope 2.0 全面插件化架构改造与实施总计划

2026-12-15 · 待实施（规划已定稿，待固化前置基线后开工） · [计划索引](README.md) · [模块地图](../architecture/repository-map.md)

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
| 规划与契约设计 | 已完成（2026-12-15） | 架构规划 | `6433d5512ca6`（含未提交并行会话改动） | 4 份规范文档定稿并登记至 `docs/plans/README.md` | 待执行 Gate 0 固化未提交基线 |
| Wave 0 基线与契约冻结 | 未开始 | `R0-Integrator` | — | — | 待固化并行会话改动为干净基线 |
| Wave 1 微内核与基础服务 | 未开始 | `R1`–`R5` + `R0` | — | — | 依赖 Wave 0 |
| Wave 2 显示/去噪/原图工具 | 未开始 | `R6A`–`R6C` + `R0` | — | — | 依赖 Wave 1 |
| Wave 3 分析/定标/配方/导出 | 未开始 | `R7`–`R8` + `R0` | — | — | 依赖 Wave 2 |
| Wave 4 Agent 2.0 与官方插件 | 未开始 | `R9`–`R10` + `R0` | — | — | 依赖 Wave 3 |
| Wave 5 清理/打包/CI 2.0 | 未开始 | `R0-Integrator` | — | — | 依赖 Wave 4 |
| Wave 6 独立黑盒与发行验收 | 未开始 | `R11-IndependentQA` | — | — | 依赖 Wave 5 |

## 7. 下一步

1. 维护者先审查并提交当前工作区中 [`agent-parallel-sessions.md`](agent-parallel-sessions.md) 的未提交改动（完成 Gate 0）。
2. 启动 `R0-Integrator` 执行 **Wave 0**（按 [`full-pluginization-contracts.md`](full-pluginization-contracts.md) 落地 `bandscope/contracts/` 初始契约文件与架构守护测试），冻结 `contracts v2.0-rc1`。
3. 依据 [`full-pluginization-workstreams.md`](full-pluginization-workstreams.md) 并行派发 Wave 1 的 5 名角色 Agent。
