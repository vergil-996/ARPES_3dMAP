# BandScope Agent 通用分析能力优化实施计划

2026-12-19 · **阶段 0–3 源码与离线自动化已实施通过，阶段 4 离线回归与工具目录审查已通过，已随 v2.0.2 发布 GitHub 与 MatElab；真实模型盲测、人工视觉与冻结包验收待执行。** 本文承接[通用分析能力优化交接](../handoffs/agent-general-analysis.md)中已确认的需求与源码对照，整理 `v1.28.0` 与当前 2.0 插件架构的八类能力缺口、优先级、接口归属、冲突治理与分阶段验收方案。科学判据沿用[通用科研分析计划](agent-scientific-analysis.md)，模块与源码路径均以当前 2.0 仓库为准。

## 1. 目标与已确认原则

1. **全面恢复并增强八类能力**：数据观察、测量、选区、切片、谱线、数据处理、视图操作、结果验证。按用户能完成的任务对照 `v1.28.0`，完整保留 2.0 微内核、插件架构与公开契约（`bandscope/contracts/`）。材料名称、峰数、层号、坐标及调用次数仅作为验收证据，严禁写入通用策略或默认提示词。
2. **科学自主与宿主校核分离**：模型自主选择分析方法、判断科学依据并修正结果；宿主负责校验参数完整性、目标唯一性、实际产物与证据是否一致。仅在影响分析结果的关键歧义处询问用户。
3. **预览先行与安全提交**：先在临时预览中试算、调整与核对，在已有授权范围内自动提交并回读确认；探索过程不改动正式页面与用户焦点。批量框选失败整批回滚，保护用户与其他会话的修改。
4. **精准冲突与变更响应**：无关变化继续执行；相关变化仍可唯一确定目标时重新验证并仅重算受影响部分；出现选区编号复用、目标帧不明或写入状态未知等情况时，暂停相关写入并查证或询问；指定帧仍可安全使用时保持原帧，不静默切帧或退回全体积。

---

## 2. 八类能力对照与源码缺口（`v1.28.0` vs 当前 2.0）

| 能力类别 | `v1.28.0` 基线能力 | 当前 2.0 现状 | 已定位源码缺口与缺陷 | 优先级 |
| --- | --- | --- | --- | --- |
| **1. 数据观察** | `get_workspace`、`describe_page`、`observe_plot`（XY/XZ/YZ 多层、归一化网格标点与局部放大） | `bandscope/builtin/agent/runtime.py`、`plot.py` 已接入基本观察与标点 | 1. `runtime.py::_snapshot_brief` 定义了 `_axis_brief` 却未调用，直接暴露原始 `AxisSpec` 对象。<br>2. `target.py::build_binding` 仅读 `page.provenance`，未读取实时选区与帧索引。<br>3. `plot.py` 3D `zoom=True` 未转置轴序；`_highlight` 切片偏移二次叠加导致局部统计错误。<br>4. `observe_plot` 无法叠加页面全部选区、不支持俯视+侧视组合图、1D 仅支持单条曲线且忽略单位与标题。 | P0 / P1 |
| **2. 测量** | `measure`（`stats`/`profile`/`peaks`/`map`/`scan`）、`preview`、`run_selection_edc` 预览 | `operations.py` 已实现只读试算与临时结果缓存（`res-*`） | 1. `_edc_curve_for_box` 将掩膜体素数误报为曲线点数、返回完整 E 轴而非有效 E 范围、硬编码 `Energy (eV)` 忽略未标定索引轴、未用 `nanmin`/`nanmax`。<br>2. `measure(operation="profile")` 存在空数组运算符优先级 bug；`boxes` 搭配 `units="physical"` 误报 `image_id` 错误。<br>3. `run_selection_edc` 预览与登记共用 `SENSITIVE` 授权类，但未提供只读预览直通区分。 | P0 |
| **3. 选区与裁剪** | `agent_controls.py::_box` 按页面维数强制完整边界，支持按编号修改、命名、激活、删除；`crop`/`erase` 支持显式边界 | `crop_selection/` 仅暴露 `add_selection`、`list_selections`、`apply_crop`、`apply_erase`；核心层 `PageSelections.add_batch` 已支持批量原子提交 | 1. `add_selection` 缺 `name`；三维页传 4 值会静默补齐为全 E 轴；空参数直接调 `menu_add_selection()` 误建默认框；未校验 `low <= high` 与 `math.isfinite`。<br>2. 单框写入不走原子事务且 `runtime.py` 未对单框检查 `revision`；`command_add_selection` 未核对实际页版本号。<br>3. 缺少 `update_selection`、`rename_selection`、`remove_selection`、`clear_selections`、`activate_selection`。<br>4. 仅支持 XY/XYE，拒绝 XZ/YZ 二维切片；`apply_crop`/`apply_erase` 不接受显式 `bounds`。<br>5. 写入即改正式 `PageSelections` 并强切画布工具焦点，无临时选区预览与跨视图叠加。 | P0 / P1 |
| **4. 切片** | `create_result(slice_xy/xz/yz)` 单轴建页；`agent_controls.py::_path` 从空白草稿传物理坐标列表直出 E–k 路径切片 | `slicing/` 仅暴露 `slice_three_directions`（一次建三向）、无参 `generate_path_slice`、`toggle_path_selection` | 1. `generate_path_slice` 无 `nodes`/`source_page_id`/`thickness`/`show_guides`/`show_labels` 参数，空白草稿直接失败。<br>2. 缺少单轴切片动作（`slice_xy`/`slice_xz`/`slice_yz`），无法仅生成目标方向切片。<br>3. 路径切片回执缺少对源页、端点、方向与结果轴的结构化核对字段。 | P1 |
| **5. 谱线与比较** | `energy_dos`、`second_derivative`、`slice_dos`、`log`、`copy_curve`/`paste_curve`、`commit_result` | `spectral_analysis/` 提供 7 个动作，但高度依赖当前焦点与全局剪贴板 | 1. `copy_curve` + `paste_curve` 依赖单全局剪贴板且无 `x_match_policy` 覆盖参数，缺少声明式 `compare_curves(page_ids=[...])`。<br>2. 缺少结构化曲线核对动作（返回曲线列表、X/Y 轴与单位、峰位/极值），难以核对双扫描曲线叠绘结果。<br>3. `create_slice_dos`/`create_edc` 不支持显式传入冻结边界或选区 ID；`commit_result` 硬编码 `x_axis_key="delay"`。<br>4. `set_second_derivative_threshold` 仅注册为壳命令，未暴露为 Agent 工具。 | P1 |
| **6. 数据处理与显示控制** | `denoise` 管线读写；相机/预设、色阶、色带、不透明度、轴区间、时间条、旋转、绘制比例、局部增强均通过 `inspect_controls`/`operate_control` 可控 | `denoise/` 仅提供全量替换 `apply_pipeline` 与不含节点明细的 `pipeline_state`；`display_controls/` **零** Agent 动作；`local_enhancement/` 与 `calibration/` 仅针对当前活动页/源 | 1. `denoise.pipeline_state` 漏掉 `current_nodes()` 与 `active_methods()`，模型无法获知现有滤波器列表；缺少按索引或 `node_id` 局部修改单个节点窗口并保留其余配置的动作。<br>2. `display_controls` 已有 `DisplayControlsService`（含 `apply_camera_preset`、色阶、色带、不透明度、区间与时间帧），但未向 Agent 暴露任何动作。<br>3. `local_enhancement`、`calibration`、`persistence` 缺少显式 `source_id`/`page_id` 与结构化参数。 | P1 |
| **7. 视图与页面操作** | `manage_view`（`new` 复制页并开新视图、`open`/`activate`/`close`/`swap`/`zoom`/`rename`/`delete_page`/`switch_source`/`refresh`） | `manage_view` 与 `builtin.agent:copy_view` 已支持页面复制与多视图管理 | 1. 复制三维页后无法仅将副本切换到 XY 俯视（因 `display_controls` 相机预设未暴露且 `copy_view` 不支持目标视图预设/回读）。<br>2. 缺少对指定 `view_id` 独立相机姿态与页面隔离状态的结构化回读。 | P1 |
| **8. 结果验证与冲突治理** | `TaskMemory` 写后核对、版本与图片引用管理、三类中断恢复 | `controller.py`、`conflicts.py`、`recovery.py`、`memory.py` 存在，但未形成闭环 | 1. 普通对话结束无产物回读；目标模式 `_evidence_supported` 仅做词法子串匹配且无回执时直接放行；`TaskMemory` 为未接入的死代码。<br>2. `target.py::revision_of` 未纳入 `PageSelections` 内容、`creation_revision` 与实时帧信息，选区编号删除复用后版本号不变。<br>3. `runtime.py::_conflict_gate` 每次调用触发 `conflicts.note_task_start()`，其内部 `_drop_task()` 擦除了当前任务的历史冲突记录；且未门控 `run_plugin_action`、`run_selection_edc`、`commit_result`。 | P0 / P1 |

---

## 3. 接口归属与契约边界

保持 `bandscope/contracts/`（`2.0-rc1`）稳定，优先通过现有 `EXT_AGENT_TOOLS`（`AgentToolContribution`）与插件服务补齐能力，不打破插件隔离原则（插件不私导主窗口或跨插件内部实现）。

| 责任归属 | 负责内容 | 约束与共享契约影响 |
| --- | --- | --- |
| **`bandscope/builtin/agent/`**（`runtime.py`, `target.py`, `controller.py`, `operations.py`, `plot.py`, `conflicts.py`, `memory.py`, `prompts.py`） | 结构化页面/轴/帧/选区上下文组装；`observe_plot`（含全选区叠加、俯视+侧视、多曲线叠加）与 `measure`/`preview`/`commit_result` 闭环；临时结果引用与版本/冲突门控；普通对话与目标模式统一的写后产物核对；系统提示中动态动作描述。 | 不改变既有稳定错误码语义，仅补充细分 `reason`/`field`/`expected`/`next_action`；默认提示词不写入具体材料、峰数、层号、坐标或固定步骤。 |
| **`bandscope/core/page_selections.py`** | 选区集合纯数据模型、编号分配、创建修订号（`creation_revision`）、原子批量提交与单框/修改/命名/删除的原子回滚辅助。 | 零 Qt 纯库；支持为每个选区条目保留唯一单调实例标识（如 `instance_uid` 或 `(selection_id, creation_revision)`）供版本指纹与复用检测使用。 |
| **`bandscope/builtin/crop_selection/`** | 选区临时草稿与正式提交共用参数/坐标校验；显式三维边界或显式 `full_axes` 声明；选区增/改/重命名/删/清空/激活与 XZ/YZ 支持；显式边界裁剪/裁空；跨视图选区叠加渲染。 | 全部通过 `EXT_AGENT_TOOLS` 暴露；临时草稿由插件内部按 `session_id`/`draft_id` 隔离持有，不污染正式 `PageSelections` 与画布焦点。 |
| **`bandscope/builtin/slicing/`** | 单轴切片动作（`slice_xy`/`slice_xz`/`slice_yz`）；支持传入物理坐标列表与源页/厚度的 `generate_path_slice`（含临时草稿预览与正式生成）；返回源页、端点、方向与结果轴元数据。 | 通过 `EXT_AGENT_TOOLS` 暴露；预览与正式建页共用 `path_slice` 坐标校验与几何计算。 |
| **`bandscope/builtin/denoise/`** | `pipeline_state` 返回完整 `nodes` 与 `active_methods`；新增 `update_node` 局部修改指定节点参数并保留其余配置；支持参数合法性校验与状态回读。 | 通过 `EXT_AGENT_TOOLS` 暴露；保持异步管线状态可见，不静默丢弃其他节点。 |
| **`bandscope/builtin/spectral_analysis/`** | 声明式 `compare_curves(page_ids, x_match_policy?)`；只读 `describe_curves(page_id)` 返回曲线序列、轴/单位与峰位摘要；`create_slice_dos`/`create_edc` 支持显式几何/选区 ID；暴露 `set_second_derivative_threshold`。 | 通过 `EXT_AGENT_TOOLS` 暴露；保留既有 `copy_curve`/`paste_curve` 兼容。 |
| **`bandscope/builtin/display_controls/`** | 基于现有 `DisplayControlsService` 暴露标准 `AgentToolContribution`：读取/设置指定 `view_id` 相机姿态与预设（`3d/xy/xz/yz`）、色阶、色带、不透明度、E 翻转、轴区间、时间帧与旋转。 | 仅操作指定 `view_id`/`page_id`，不改其他视图或原页；**无需破坏 `ICanvasService` 冻结契约**（若后续外部插件有需求，再由集成任务评估是否将相机读写提升至 `core.canvas`）。 |
| **`bandscope/builtin/{local_enhancement,calibration,persistence}/`** | 补齐显式 `source_id`/`page_id` 与结构化参数，避免隐式绑定当前焦点。 | 向后兼容省略参数时的默认当前焦点行为。 |
| **`bandscope/contracts/`** | 本轮规划**不要求破坏性修改** `contracts/`。若实施中发现需新增公共字段，须先经集成任务确认。 | 严格遵守架构守护（`BANDSCOPE_INVARIANTS_STRICT=1`）。 |

---

## 4. 预览—提交生命周期与冲突处理矩阵

### 4.1 统一生命周期

```mermaid
flowchart LR
  Observe["只读观察与结构化上下文"] --> Draft["临时预览/试算（插件管几何，宿主存引用与指纹）"]
  Draft --> Verify["预览核对（叠框图 / 俯视+侧视 / 数值摘要）"]
  Verify -->|"发现偏差或默认值非预期"| Draft
  Verify -->|"关键歧义"| Ask["暂停写入并向用户询问"]
  Verify -->|"目标唯一且已授权"| Gate["提交前门控（权限/数据源/页/帧/定标/对象版本）"]
  Gate -->|"冲突或状态未知"| Resolve["查证 / 局部重算 / 暂停询问"]
  Gate -->|"通过"| Commit["原子提交（批量失败整批回滚）"]
  Commit --> Readback["写后回读核对（实际对象与证据比对）"]
```

### 4.2 变更与冲突响应规则

| 场景分类 | 典型例子 | 宿主预期行为 |
| --- | --- | --- |
| **无关变化** | 用户在另一数据源/另一视图调整色阶，或新建无关页面 | 不中断当前任务，继续执行。 |
| **相关但仍可唯一确定目标** | 原页去噪参数或色阶改变，但 `page_id`、帧与目标选区标识唯一存在 | 标记旧临时结果失效，重新校验快照并**仅重算受影响部分**，更新预览后再提交。 |
| **指定帧仍可安全使用** | 活动视图切到其他帧，但任务显式绑定了原帧且数据源/定标未变 | 保持原指定帧读取与计算，不静默跟随当前活动帧。 |
| **选区编号复用 / 目标对象身份漂移** | `Z1` 被删除后新建了不同范围的 `Z1`（`creation_revision` / `instance_uid` 变化） | 拦截写入，列出具体变化并**暂停询问**，禁止套用旧边界或覆盖新选区。 |
| **目标帧不明 / 关键科学歧义** | 帧被移除、定标重设导致物理范围失效、或存在多个等价候选且无判据 | 暂停相关写入，展示实测差异与候选，请用户决策。 |
| **写入结果未知（超时/中断）** | 提交请求发出后未收到回执 | 先查证实际页面/选区集合；已存在则复用回执，无法确认则暂停，**禁止换 `request_id` 盲重试**。 |

---

## 5. 分阶段实施顺序与验收标准

### 阶段 0（P0 · 止血与可信基线）

**范围**：`bandscope/builtin/agent/{runtime.py,target.py,operations.py,plot.py,conflicts.py}`、`bandscope/core/page_selections.py`、`bandscope/builtin/crop_selection/{manager.py,entry.py}`。

- **实施项**：
  1. 先用合成数据编写复现测试：空参数建选区、三维页缺第三轴被静默扩展、`_edc_curve_for_box` 错误点数/范围/标签、选区编号删除复用、多任务冲突状态被清空、3D 局部放大错位与 `_highlight` 统计偏移。
  2. 修复 `_snapshot_brief`（调用 `_axis_brief`）与 `build_binding`（接入实时选区与帧）；向模型提供结构化轴、单位、帧、选区身份与可用动作摘要。
  3. 修复 `_edc_curve_for_box`：2×3 空间点 × 4 有效能量层时，返回 `voxel_count=24`（或明确字段）、`point_count=4`、有效 E 轴范围、实际轴标签与单位（未标定标为索引），并安全处理 NaN/缺值；同步修 `measure` 与 `commit_result` 中的已知缺陷。
  4. 修复 `plot.py` 3D `zoom` 轴序转置与 `_highlight` 双重切片偏移。
  5. 强化 `crop_selection` 参数校验：禁止空参数误建全框；三维页要求显式 6 边界或显式 `full_axes` 声明（拒绝隐式扩展）；校验 `low <= high` 与有限数；单框与批量统一走原子提交与真实 `revision` 核对。
  6. `revision_of` 纳入 `PageSelections` 摘要、`creation_revision`/实例标识与实时帧；修复 `_conflict_gate` 避免每次调用清空任务状态，并覆盖 `run_plugin_action`、`run_selection_edc`、`commit_result`。
- **验收门槛**：上述全部合成复现用例转绿；零静默扩展、零空参数误建、零编号复用误写。

### 阶段 1（P0 · 临时预览、全选区叠加与统一结果核对）

**范围**：`bandscope/builtin/agent/{operations.py,plot.py,controller.py,memory.py}`、`bandscope/builtin/crop_selection/`。

- **实施项**：
  1. 选区与测量支持临时预览（草稿态增删改查、命名、激活），不改变正式 `PageSelections` 与画布工具焦点；预览与正式提交共用同一套坐标/边界校验器。
  2. `observe_plot` / `plot.py` 支持叠加渲染当前页**全部**正式及临时选区（标注编号/名称，避免仅画单个局部高亮误导模型），支持 XY 俯视 + XZ/YZ 侧视组合核对图，以及多条曲线叠加渲染。
  3. 普通对话与目标模式统一接入写后产物核对（基于实时工作区/选区/曲线/视角回读，替代目标模式仅做子串匹配的 `_evidence_supported` 漏洞，接入 `TaskMemory` 或统一核对器）；写入结果未知时先查证。
- **验收门槛**：合成测试验证探索期正式页零改动、全选区俯视+侧视叠加坐标精确、普通对话与目标模式均能拦截“工具返回成功但实际产物不符”的假通过。

### 阶段 2（P1 · 选区、切片、谱线与去噪插件能力补齐）

**范围**：`bandscope/builtin/{crop_selection,slicing,denoise,spectral_analysis}/`。

- **实施项**：
  1. `crop_selection`：新增 `update_selection`、`rename_selection`、`remove_selection`、`clear_selections`、`activate_selection`；`add_selection` 支持 `name` 与按编号修改；支持 XZ/YZ 二维切片；`apply_crop`/`apply_erase` 支持显式 `bounds`。
  2. `slicing`：新增单轴切片动作；扩展 `generate_path_slice` 支持从空白草稿传入两个及以上物理坐标、指定 `source_page_id` 与可选厚度/导引，回执包含源页、端点、方向与结果轴。
  3. `denoise`：`pipeline_state` 返回完整 `nodes` 与 `active_methods`；新增 `update_node` 仅修改指定索引/`node_id` 的滤波器窗口或参数并完整保留其余配置。
  4. `spectral_analysis`：新增声明式 `compare_curves` 与只读 `describe_curves`（返回曲线序列、轴/单位、峰位）；支持显式几何/选区创建 `slice_dos`/`edc`；暴露 `set_second_derivative_threshold`。
- **验收门槛**：
  - 空白草稿传入两点物理坐标生成 E–k 路径切片，核对源页、端点、方向和结果轴全部一致；
  - 含多节点去噪管线仅改第 2 个滤波器窗口，其余节点类型、顺序、开关与参数完全不变；
  - 叠绘两条扫描曲线，核对两曲线轴范围、单位、峰位及导出文件内容一致。

### 阶段 3（P1 · 视图与显示控制、非焦点目标与提示词收口）

**范围**：`bandscope/builtin/{display_controls,local_enhancement,calibration,persistence,agent}/`。

- **实施项**：
  1. `display_controls` 注册标准 `AgentToolContribution`：读取/设置指定 `view_id` 相机姿态与预设（`3d/xy/xz/yz`）、色阶、色带、不透明度、E 翻转、轴区间、时间帧与旋转。
  2. `local_enhancement`、`calibration`、`persistence` 补齐显式 `source_id`/`page_id` 目标参数，支持非焦点页/源安全操作。
  3. 同步更新 `prompts.py` 与工具描述，仅声明通用契约与核对规则，确保不引入任何材料、峰数、层号、坐标或调用次数假设。
- **验收门槛**：
  - 复制三维页后仅让副本切到 XY 俯视，核对原三维页视角不变、副本为 XY 俯视且两视图独立；
  - 对非焦点页/源执行参数与分析操作，原焦点与无关页面不受干扰。

### 阶段 4（P2 · 全链路回归、本地真实数据与真实模型独立验收）

**验收分层（四层结果分开记录，互不替代）**：

1. **离线自动化与架构守护（必过）**：
   - 运行严格架构守护与按目录分段回归（参考[开发与测试](../development/testing.md)）：
     ```powershell
     $env:BANDSCOPE_INVARIANTS_STRICT = "1"
     python -m unittest discover -s tests/architecture -t . -v
     python -m unittest discover -s tests/core -t . -v
     python -m unittest discover -s tests/processing -t . -v
     python -m unittest discover -s tests/builtin -t . -v
     python -m unittest discover -s tests/integration -t . -v
     ```
   - 若涉及离屏窗口原生集成测试且遇自动更新弹窗干扰，按交接记录确认 `BANDSCOPE_SMOKE=1` 行为并单独排查根因。
2. **本地真实数据无模型复算（`.local/data/WSe2_step.npz`，不外发）**：
   - 在隔离窗口核对全选区俯视+侧视叠加、选区 EDC 未标定索引轴、路径切片、去噪局部改窗、双扫描曲线叠绘与导出、三维副本切 XY 俯视。
3. **真实模型独立盲测（已授权环境，仅用合成或明确授权数据）**：
   - 不提供参考答案、层号、坐标或固定步骤，检验真实模型自主选层、识别非预期默认值、主动修正选区/参数、正式画布回读、跨任务迁移，以及拒绝发图时的无图纯数值路径。
   - **明确排除**：类似 `audit_agent_tools --wse2` 固定 0 fs 与 E 索引 96–100 的脚本模拟，仅作为工具链路烟测，不能证明模型自主分析能力。
4. **人工视觉与冻结包验收（维护者执行，未执行如实标注）**：
   - 桌面画布叠加观感、交互确认体验与冻结包启动检查。

---

## 6. 实施与验收记录（2026-12-19）

- **已实施（阶段 0–3）**：
  - 阶段 0：`runtime.py::_snapshot_brief` 结构化轴与定标标记；`target.py::revision_of` 纳入实时选区、创建修订号（`PageSelections.creation_revision` + `SelectionBoxEntry.instance_uid`）与帧索引；`operations.py::_edc_curve_for_box` 修复体素数/曲线点数/有效 E 范围/未标定索引标签/NaN 安全，同步修 `measure` 与 `commit_result` 缺陷；`plot.py` 修复 3D `zoom` 转置与 `_highlight` 切片双重偏移；`crop_selection` 强制三维 6 边界或显式 `full_axes=['E']`、拒绝空参数与非法边界、单框与批量统一原子提交；`conflicts.py::ensure_task` 与 `_conflict_gate` 修复状态被清空并覆盖插件/写入工具。
  - 阶段 1：`crop_selection` 新增临时草稿选区预览（`draft_selections`）与原子提交（`commit_draft_selections`）；`plot.py` / `observe_plot` 支持叠加全部正式与临时选区、三向正交切面（`plane="ortho"`）与多曲线叠绘；`controller.py` 普通对话与目标模式统一接入实时产物回读核对（`_verify_turn_outcomes`）。
  - 阶段 2：`crop_selection` 补齐 `update_selection` / `rename_selection` / `remove_selection` / `clear_selections` / `activate_selection` 与显式边界裁剪/置空；`slicing` 补齐单轴切片（`create_axis_slice`）及空白草稿传入物理坐标直出 E–k 路径切片（`generate_path_slice`）；`denoise` 在 `pipeline_state` 返回完整 `nodes`/`active_methods` 并新增局部改参 `update_node`；`spectral_analysis` 新增声明式 `compare_curves`、`describe_curves` 与 `set_second_derivative_threshold`。
  - 阶段 3：`display_controls` 注册 `get_view_state`、`set_camera_preset`、`set_camera_pose`、`set_display_style`，支持复制三维页后仅让副本切到 XY 俯视；同步更新 5 个随附插件 `plugin.json` 与 `prompts.py` 通用规则。
- **已通过的离线验证**：
  - `python -m compileall -q bandscope plugins scripts tests start.py` 通过；
  - 严格架构守护（`BANDSCOPE_INVARIANTS_STRICT=1`）：`tests/architecture/test_pluginization_invariants.py` 53/53 通过；
  - 工具目录审查：`python -m scripts.validation.audit_agent_tools` 通过（19 插件、97 工具、0 缺失）；
  - 新增综合测试：`tests/builtin/test_agent_general_analysis.py` 9/9 通过；
  - 分目录回归：`tests/core` 284/284、`tests/processing` 167/167、`tests/builtin` 1679/1679（修复 4 处预期同步后复跑通过）、`tests/integration`（`BANDSCOPE_SMOKE=1`）97/97 全部通过。
- **未执行项（保留待验，不计为已通过）**：
  - 本地 `.local/data/WSe2_step.npz` 无模型桌面复算与窗口视觉复核；
  - 已授权环境下的真实模型独立盲测（无参考答案自主选层、对象修正、无图路径与跨任务迁移）；
  - 维护者人工视觉复核与冻结包验收。
