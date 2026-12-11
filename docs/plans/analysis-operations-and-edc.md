# 方向 C · 分析操作与主窗口（首期：选区 EDC）

让分析操作与主窗口的「当前活动页 / 当前活动源 / 实时渲染上下文 / 模态提示」解耦：首期从选区 EDC（能量分布曲线）切入，建立脱离 Qt 的纯计算与结果契约，以及面向桌面和程序调用的统一分析入口，使两者对指定来源页（含同源非当前页与非活动数据源中的页面）生成完全一致的 EDC，并把结果登记到正确的来源页，为首个 BandScope MCP 工具提供可直接复用的无弹窗宿主边界。日期：2026-12-11；状态：已实施（2026-12-11），改动未提交；定向、相邻与全量回归通过，真实窗口验收状态见文末验收记录。[解耦总计划](decoupling-roadmap.md)

## 现状与本轮缺口

方向 A 已将框选条目与活动编号下沉到脱离 Qt 的页级纯数据对象 `PageSelections`（按全局唯一 `page_id` 读写），方向 B 已收口视图切换四步时序与后台刷新目标拦截（`RefreshTarget`）。[方向 A 子计划](source-page-state.md) · [方向 B 子计划](view-switching-and-refresh.md) · [页级选区](../../bandscope/core/page_selections.py)

核对源码后，选区 EDC 链路仍有以下 5 处耦合与缺口需要本轮收口：

| 事项 | 现状归属与已核实问题 | 本轮判据 |
| --- | --- | --- |
| 目标来源写死当前活动页 | `EdcIntegrationMixin._create_edc_result_from_selections()` 无参运行，固定读取 `left_workspace.current_spec()`、`selection_controller` 与 `current_render_context`。无法指定同源非当前页或非活动数据源中的页面。此外 `_selection_custom_name()` 调 `selection_controller.selection_name(selection_id)`，而控制器该方法隐式读取 `self.page_id`（当前页），针对非当前页调用会漏读或错读自定义框名。[EDC 接入](../../bandscope/app/edc_integration.py) · [框选控制器](../../bandscope/ui/selection_box_controls.py) | 统一入口接受显式 `source_id` / `page_id`（缺省回退当前源当前页，单传 `page_id` 按 `SourceSessionManager.owner_of()` 反查归属源）；默认直接从 `PageSelections.entries_for_page(page_id)` 按页读取条目与自定义名称，也支持显式传入选区列表。 |
| 来源准备依赖实时渲染态与活动源属性 | 3D 主页依赖 `self.current_render_context`；`_prepare_edc_selection_source()`、`_get_display_state_for_spec()`、`_resolved_axis_integral_params()`、`_get_3d_source_context_for_axis()`、`_rotation_angle_for_spec()`、`_time_indices_for_spec()` 与 `_scope_for_spec()` 均读主窗口当前换入的源属性（`original_raw_data`、`original_coords`、`data_scopes`、`core`、`rotation_angle`、`home_slice_info`、`clip_ranges` 等）。同源非当前页若直接调用会误继承当前活动页的 `rotation_angle` / `home_slice_info` / `clip_ranges`；非活动数据源的状态保存在 `session.state`，当前无只读解析路径；`_recompute_edc_time_curves()` 还通过临时改写 `self.rotation_angle` 传参。[EDC 接入](../../bandscope/app/edc_integration.py) · [切源事务](../../bandscope/app/source_workspace.py) · [时间与角度](../../bandscope/app/time_interval_integration.py) · [主窗口](../../bandscope/app/refactored_app.py) | 准备来源不依赖 `current_render_context`，也不切换活动源或改写主窗口实时状态：活动页读最新已提交/实时状态；同源非当前页只读该页持久化的角度、切片、裁剪与时间参数；非活动源从 `session.state` 只读组装来源快照并走同一套数据/旋转/重放计算；`_recompute_edc_time_curves()` 去掉对 `self.rotation_angle` 的临时改写。 |
| 计算执行与建页/弹窗逻辑混写 | 选区校验、逐框积分、原子性检查、曲线标题、元数据与 `AnalysisPageSpec.params` 组装全部内嵌在 `EdcIntegrationMixin._create_edc_result_from_selections()`；失败时吞掉异常、弹出模态 `_show_message()` 并返回 `None`，既无法脱离主窗口单测，也无法供程序 / MCP 调用。[EDC 接入](../../bandscope/app/edc_integration.py) · [EDC 积分](../../bandscope/processing/edc.py) | 纯计算与参数组装抽离到零 Qt 模块；程序调用入口永不弹窗，一律返回携带稳定错误码与可读信息的 structured outcome；桌面按钮退化为薄适配层，仅负责提交浮窗编辑、以 `activate=True` 调用同一入口并在失败时按既有文案弹窗。 |
| 结果登记写死活动工作区与抢焦点 | `_create_edc_result_from_selections()` 直接走活动工作区的 `_make_unique_page_title()`、`_seed_control_state_for_spec()`（读屏幕当前页控件态）和 `_publish_result_page()`（开新视图并抢焦点）。指向非当前页会继承错页控件态；指向非活动数据源会把结果错登进当前活动源，或破坏目标源离开时的 `target_page_id`。[主窗口](../../bandscope/app/refactored_app.py) · [切源事务](../../bandscope/app/source_workspace.py) · [工作区](../../bandscope/ui/result_workspace.py) | 结果页始终登记到 `source_page_id` 所属的数据源（标题在该源内去重、控件态与局部增强从目标来源页继承、登记进 `SourceSessionManager`）。活动源下桌面路径 `activate=True` 保持开新视图移焦，程序调用默认 `activate=False` 走 `add_page_inactive()` 不抢焦点；非活动源走目标会话登记，不切前台源、不改目标源既有 `target_page_id`。 |
| 缺面向首个 MCP 工具的可序列化边界 | 现有接口既没有显式请求对象，也没有只含 JSON 基础类型的摘要返回；未来接入 MCP 工具时需要重新拼装输入、拆解 `AnalysisPageSpec` 或绕过宿主直接算数组。[解耦总计划](decoupling-roadmap.md) | 定义稳定的请求与结果数据契约（含 `to_summary_dict()` 纯 JSON 摘要与只读结构化曲线数据），支持 `register=False` 试算与显式选区输入，后续 MCP 工具只需做参数映射与传输封装即可复用同一执行链路。 |

**本轮不做：**
- 不实现 MCP 协议服务、本地 RPC 传输或 LLM 工具注册表（本轮交付稳定的无弹窗程序入口与 JSON 摘要契约，作为下一步接入首个 MCP 工具的直接底座）；
- 不迁移其余内置分析（`slice_dos`、`energy_dos`、`second_derivative`、`path_slice`、旧版矩形裁剪单曲线入口 `_build_edc_curve_spec`）——待选区 EDC 跑通并验证模式后，再按同一契约分批迁出；
- 不改 EDC 结果页的显示渲染与导出格式（归属方向 D），不动插件后台分析与派生宿主（归属方向 E）。

## 目标契约与接入范围

### 1. 纯分析操作层：`bandscope/processing/edc_operation.py`（新增，零 Qt、零主窗口）

把原 `bandscope/app/edc_integration.py` 中与窗口无关的来源掩膜、轴裁剪重放、逐框积分与结果载荷组装下沉到纯计算模块（复用 `bandscope/processing/edc.py` 的 `integrate_edc` 与 `bandscope/core/crop_model.py`）：

- **输入与来源值对象**：
  - `EdcSelectionInput(selection_id: str, selection: CropSelection, name: str = "")`：统一承载来自 `PageSelections`（`SelectionBoxEntry`）或程序显式传入的单个选区；支持从 `SelectionBoxEntry`、`CropSelection` 或序列化 `dict` 规范化构造。
  - `EdcPreparedSource`（由原私有 `_EdcSource` 升级）：不可变数据对象，包含 `data`、`coords`、`full_shape`、`view`（`"3d"` / `"2d"`）、`data_bounds`、`axis_index`、`normal_index_bounds`、`valid_mask`、`rotation_angle`、`source_page_id`、`source_page_kind`、`source_title`、`data_scope_id`、`frozen_source`（`edc_source` 字典）、`source_scope_metadata` 与 `time_metadata`。
- **结果与错误契约**：
  - `EdcOperationError(ValueError)`：带稳定 `code` 与 `message`。错误码覆盖：`source_not_found`、`source_closing`、`page_not_found`、`source_page_mismatch`、`unsupported_page_kind`、`no_selections`、`invalid_selection`、`empty_source`、`no_valid_samples`、`source_unavailable`。
  - `EdcOperationResult`（不可变）：包含 `page_kind`（`"edc_curve"` / `"curve_comparison_1d"`）、`title`、`curves`（与既有 `base_curve` + `overlay_curves` 完全同构的曲线字典元组）、`curve_metadata`、`page_params`（完整 `AnalysisPageSpec.params`，含 `EDC_SOURCE_KEY`、`source_page_id`、`source_page_kind`、`source_view`、`source_full_shape`、`source_data_bounds`、`source_scope_metadata`、`source_rotation_angle` 及可选 `time_interval`），以及 `to_summary_dict()`（仅返回 `str` / `int` / `float` / `bool` / `list` / `dict` / `None`，可直接 `json.dumps()`）。
- **纯执行函数**：
  - `compute_edc_from_prepared_source(source: EdcPreparedSource, selections: Sequence[EdcSelectionInput], *, format_number=None) -> EdcOperationResult`
  - 严格沿用现有语义：3D `home` 仅接受 3D 选区；2D `axis_integral` / `axis_integral_crop` 仅接受双轴匹配该积分面的 2D 选区；逐框积分与部分能量点 NaN 保留规则不变；任一选区空交集或全 NaN 时原子性抛 `EdcOperationError`；单框自定义名覆盖曲线标题、图例与页面标题，多框未命名保留 `EDC #n` 并与自定义名并存。
  - 同步公开辅助函数（如 `spatial_source_from_context`、`replay_axis_source_crops`、`integrate_source_selection`），供宿主与 `_recompute_edc_time_curves()` 共享，避免双份逻辑。

### 2. 统一应用入口与多源只读适配：`bandscope/app/analysis_operations.py`（新增）与 `bandscope/app/edc_integration.py`

在 `bandscope/app/analysis_operations.py` 定义面向程序调用、桌面入口与未来 MCP 适配器的统一契约：

- **请求对象 `EdcAnalysisRequest`**：
  - `source_id: Optional[str] = None`：目标数据源 `session_id`。
  - `page_id: Optional[str] = None`：目标来源页 ID。
  - `selections: Optional[Sequence[EdcSelectionInput | CropSelection | Mapping[str, Any]]] = None`：`None` 表示读取目标页在 `PageSelections` 中的全部框选；显式传入时按传入列表计算且不改写 `PageSelections`。
  - `register: bool = True`：是否登记为目标数据源的结果页。
  - `activate: bool = False`：仅当 `register=True` 且目标数据源是**当前活动源**时生效（`True` 走 `_publish_result_page` 开新视图移焦，`False` 走 `add_page_inactive` 静默挂树不抢焦点）。非活动源的结果始终静默登记回目标源（`activated=False`），不切前台数据源。
  - `commit_active_edits: bool = False`：目标恰好是当前活动页且存在 `selection_controller` 时，是否先调用 `commit_edits()`（桌面按钮传 `True`，程序调用默认 `False`，避免无谓触发 UI 写回）。
- **返回对象 `EdcAnalysisOutcome`**：
  - `ok: bool`
  - `source_id: Optional[str]`、`source_page_id: Optional[str]`、`result_page_id: Optional[str]`、`activated: bool`
  - `result: Optional[EdcOperationResult]`
  - `error_code: Optional[str]`、`error_message: str`
  - `to_dict(include_curves: bool = False) -> dict`：纯 JSON 可序列化字典，供程序调用与后续 MCP 工具直接返回（`include_curves=True` 时一并导出每条曲线的 `x_data` / `y_data`、`title`、`curve_metadata`）。
- **统一入口 `run_selection_edc(host, request: Optional[EdcAnalysisRequest] = None) -> EdcAnalysisOutcome`**（并在 `EdcIntegrationMixin` 暴露薄方法 `run_selection_edc(...)` 便于从窗口实例直接调用）：
  1. **目标解析**：
     - 有 `source_manager` 时：
       - 若 `page_id` 与 `source_id` 均给出，先校验 `source_manager.owner_of(page_id) == source_id`（不匹配返回 `source_page_mismatch`）；
       - 若仅给 `page_id`，按 `source_manager.owner_of(page_id)` 反查 `source_id`；
       - 若仅给 `source_id`，验证该源存在且未处于 `is_closing`，取其当前页（活动源取 `left_workspace.current_page_id`，非活动源取 `session.target_page_id` 或 `session.state["workspace"]["current"]`）；
       - 两者皆空时指向当前活动源的当前活动页。
     - 查找 `spec`：活动源先查 `left_workspace.page_by_id(page_id)`；非活动源先查目标 `session.state["workspace"]["pages"]`，若未命中再查全局分组副本（`left_workspace.page_by_id(page_id)` 且归属该源）。
     - 无 `source_manager`（如既有轻量测试替身 `_EdcHost`）：回退到 `left_workspace.current_spec()`（若传 `page_id` 则核对匹配），保持所有既有单元测试完全兼容。
  2. **选区读取**：
     - `request.selections is not None`：直接规范化为 `tuple[EdcSelectionInput, ...]`（空序列返回 `no_selections`）。
     - `request.selections is None`：
       - 若目标为当前活动页且 `commit_active_edits=True` 且存在 `selection_controller`，先调 `selection_controller.commit_edits()`；
       - 优先通过 `PageSelections.entries_for_page(spec.page_id)`（由 `selection_controller.page_selections` 或宿主 `page_selections` 提供）一次性取出 `(selection_id, name, selection)`，彻底消除对控制器当前 `self.page_id` 的依赖；
       - 兼容无 `entries_for_page` / `page_selections` 的旧测试替身：回退 `selections_for_page(spec.page_id)` + `_selection_custom_name()`。
  3. **只读来源快照与来源准备（不读 `current_render_context`、不切源、不改状态）**：
     - 抽取轻量只读视图对象 `_SourceRuntimeView`（活动源读取窗口属性；非活动源读取 `session.state` 对应键，共享宿主只读计算后端 `backend_manager` 与缓存读写键）：
       - 数据与数据域：按 `spec.data_scope_id` 从该源的 `data_scopes`、`original_raw_data`、`original_coords`、`global_denoise_methods`、`shared_denoised_raw_data`、`_scope_data_cache`、`local_crop_denoise` 解析（与活动源 `_get_display_state_for_spec` 语义一致）。
       - 旋转角度：
         - 目标为活动源的当前活动页时，沿用既有 `_rotation_angle_for_spec(spec)`（含当前 `self.rotation_angle`）；
         - 目标为同源非当前页或非活动源页面时，按 `spec.params["source_rotation_angle"]` → `spec.params["source_3d"]["rotation_angle"]` → `spec.params["control_state"]["image"]["rotation_angle"]` →（若为非活动源离开时的目标页则回退 `session.state["rotation_angle"]`）→ `0.0`，**绝不借用当前活动页的 `self.rotation_angle`**。
       - 时间区间：按目标源的 `core` / `original_coords["delay"]` 与 `spec.params["time_interval"]`（含旧字段回退）解析 `(t_low, t_up)` 与 `time_metadata`，不依赖当前活动源的 `self.time_interval`。
       - `home` 页：仅在目标为当前活动页时允许回退实时 `self.home_slice_info` / `self.clip_ranges`；非当前页或非活动源仅读 `spec.params.get("home_slice_info")` 与 `spec.params.get("clip_ranges")`。若 `home_slice_info is not None`（主页停在 2D 切片态），返回 `unsupported_page_kind`。否则构建 3D 空间数据并按 `spec.params["crop_regions"]` 与目标角度重放；若 `crop_empty` 返回 `empty_source`。
       - `axis_integral` / `axis_integral_crop` 页：仅在目标为当前活动页时先同步未落盘轴积分滑条；否则直接从 `spec.params` 解析 `axis_index`、`low`、`up`、`mid`、`source_3d`、`crop_regions` / `crop_base_rect` / 旧裁剪矩形，合成 `plot_axes` 与 `slice_info`，构建 3D 来源并重放裁剪。
       - 冻结 `edc_source` 快照与 `source_scope_metadata` 后，组装 `EdcPreparedSource` 交给 `compute_edc_from_prepared_source()`。
     - 同步清理 `_recompute_edc_time_curves()`：改用显式 `rotation_angle` 传递，移除对 `self.rotation_angle` 的临时修改与 `finally` 还原。
  4. **按归属登记结果页**：
     - `register=False`：跳过建页，直接返回 `EdcAnalysisOutcome(ok=True, result_page_id=None, ...)`。
     - `register=True` 且目标属于**非活动数据源**：
       - 调用 `source_workspace.py` 的会话登记逻辑（扩展 `_add_page_to_session()` 支持保留预设 `page_id` 与 EDC `time_interval`、或抽出 `_register_result_spec_in_session()`），在目标源页面集合内用 `unique_title_among` 去重标题、从目标来源页继承 `control_state` 与 `local_enhancement`（并对锁范围调 `defer_range_locks`）、把 `spec` 追加到 `session.state["workspace"]["pages"]` 与 `order`，并调用 `source_manager.register_page(session.session_id, spec.page_id)`；不修改 `session.target_page_id` 与 `workspace["current"]`，不发 toast/弹窗干扰前台。
     - `register=True` 且目标属于**当前活动数据源**：
       - 标题走 `_make_unique_page_title(result.title)`；
       - 若目标是当前活动页，沿用 `_seed_control_state_for_spec(spec)`；若目标是同源**非当前页**，从该来源页 `source_spec` 继承 `control_state` 与 `local_enhancement`（调 `defer_range_locks`）并保留 EDC 自己的 `time_interval` 与 `data_scope_id`，避免误抄当前屏幕页的控件态；
       - `activate=True` 走 `_publish_result_page(spec)`（与桌面既有行为一致，满 6 视图由工作区原有逻辑处理）；
       - `activate=False` 走 `left_workspace.add_page_inactive(spec)`（不切当前页、不开新视图、不抢焦点），并确保 `_register_page_with_session()` 在非激活加页时不把 `session.target_page_id` 改成新加的后台结果页。

### 3. 桌面入口瘦身

`EdcIntegrationMixin._create_edc_result_from_selections(self)` 保持原签名不变（继续接入 `overlay.edc_requested` 与既有测试），内部改为：
1. 构造 `EdcAnalysisRequest(register=True, activate=True, commit_active_edits=True)` 调用 `run_selection_edc(self, request)`；
2. 若 `outcome.ok` 返回 `outcome.result_page_id`；
3. 若失败且不是「无当前页 / 无控制器」的空操作，调用 `_edc_selection_creation_failed()` 弹出既有提示并返回 `None`。

### 4. 共享文件与协作边界

| 范围 | 文件 | 职责与边界 |
| --- | --- | --- |
| 纯计算与契约（新增） | `bandscope/processing/edc_operation.py` | 零 Qt 选区 EDC 操作、来源重放/掩膜、结果与错误码、JSON 摘要 |
| 应用分析操作入口（新增） | `bandscope/app/analysis_operations.py` | `EdcAnalysisRequest` / `EdcAnalysisOutcome`、`run_selection_edc()` 与多源目标寻址/只读快照调度 |
| EDC 宿主适配（主责） | `bandscope/app/edc_integration.py` | 薄包装 `_create_edc_result_from_selections()`、向后兼容替身回退、`_recompute_edc_time_curves()` 去状态改写 |
| 多源登记与共享宿主（共享） | `bandscope/app/source_workspace.py`、`bandscope/app/refactored_app.py`、`bandscope/app/time_interval_integration.py` | 仅做最小必要扩展：`_add_page_to_session()` / `_register_page_with_session()` 对非激活登记的兼容、按源只读解析辅助（若需）；按 [模块地图](../architecture/repository-map.md) 协调修改 |
| 测试（新增 + 回归） | `tests/processing/test_edc_operation.py`、`tests/integration/test_edc_analysis_operation.py`、`tests/integration/test_edc_integration.py` | 纯计算单测、桌面与直接调用一致性、跨页/跨源定向登记与错误路径 |
| 文档（更新） | `docs/architecture/repository-map.md`、`docs/plans/analysis-operations-and-edc.md`、`docs/plans/README.md` | 实施后同步新模块说明与验收记录 |

实施前须先运行 `git status --short` 核对工作区已有改动（当前存在方向 A 与方向 B 的未提交改动），严禁覆盖其他任务成果。

## 独立验收

### 一、纯选区 EDC 操作可脱离 Qt 与主窗口独立验证

新增 `tests/processing/test_edc_operation.py`（不创建 `QApplication`，不导入 Qt，不构造主窗口或工作区）：
1. 分别构造 3D 主页来源与 XY / XZ / YZ 轴积分来源（覆盖非均匀倒序坐标、紧凑 `ScopedSpatialArray`、有效掩膜、Z 轴旋转角、单框与多框、自定义名称与未命名混排），调用 `compute_edc_from_prepared_source()`，逐点核对 `x_data`、`y_data`、`index_bounds`、`kx_range`、`ky_range`、`energy_range`、曲线标题、页面标题与 `page_params`。
2. 验证失败原子性与错误码：空选区（`no_selections`）、3D/2D 视图与轴不匹配（`invalid_selection`）、任意一框与数据或 ROI 无交集（`no_valid_samples`）、任意一框全 NaN（`no_valid_samples`），同时确认部分能量点 NaN 仍按既有规则保留。
3. 验证 `result.to_summary_dict()` 经 `json.dumps()` 无异常序列化，字段只含基础 JSON 类型。

### 二、桌面操作与直接程序调用对同一来源生成完全一致的 EDC

1. 既有 [EDC 集成测试](../../tests/integration/test_edc_integration.py) 全部用例不修改断言原样通过，证明桌面入口与轻量宿主替身兼容。
2. 在新增 `tests/integration/test_edc_analysis_operation.py` 中，使用合成数据与真实主窗口构造（复用 [测试窗口辅助](../../tests/support/view_recipe.py)），覆盖 3D 主页、旋转后的 3D 主页、带裁剪/裁空链的 2D 轴积分页以及含自定义框名的多选区：
   - 对同一来源页先执行桌面 `_create_edc_result_from_selections()`，再执行 `run_selection_edc(window, EdcAnalysisRequest(page_id=..., activate=False))`；
   - 逐项断言两份结果页的 `page_kind`、`source_page_id`、每条曲线的 `x_data`、`y_data`、`title`、`label`、`curve_metadata`（除 `curve_id` 外全部字段）、`source_data_bounds`、`source_rotation_angle`、`source_scope_metadata` 与 `edc_source` 完全一致。

### 三、跨页与跨数据源定向执行并登记到正确来源页，不打断前台视图

在 `tests/integration/test_edc_analysis_operation.py` 中打开两个独立合成数据源（甲、乙），分别建立多页、不同旋转角、不同时间区间、不同色阶和不同 `PageSelections` 框选：
1. **同源非当前页**：甲源有主页 P1（含自定义名框选 `Z1`、`Z2`，角度 15°）与轴积分页 P2（角度 0°，当前激活页）。停在 P2 时调用 `run_selection_edc(window, EdcAnalysisRequest(page_id=P1, activate=False))`：
   - 断言前台仍停留在 P2，活动视图与 `window.rotation_angle` 未改变；
   - 断言新 EDC 页挂载在 `source_page_id=P1` 下、归属甲源，曲线数值与自定义名称与 P1 在前台执行的结果完全一致，控件态继承自 P1 而非 P2；
   - 激活该 EDC 页后可正常渲染，并可调整时间区间触发无副作用重算（不残留修改 `window.rotation_angle`）。
2. **非活动数据源后台执行**：切到乙源某页作为前台，通过 `PageSelections` 在甲源的某页（覆盖甲源 3D 主页与甲源 2D 轴积分页）准备好框选，分别用 `(source_id=甲, page_id=甲页)` 与仅 `(page_id=甲页)` 调用 `run_selection_edc`：
   - 断言乙源仍为活动源（`source_manager.active_id == 乙`），乙源当前页、活动视图、页面树与渲染上下文均未变化，新 EDC 页没有出现在乙源页面树中；
   - 断言新 EDC 页已登记在甲源的 `session.state["workspace"]["pages"]` 与 `source_manager` 中，`source_page_id == 甲页`，且甲源离开时的 `target_page_id` 未被覆盖；
   - 调用 `activate_source(甲)` 切回甲源：甲源先恢复到离开时的原活动页，页面树中可见挂在甲页下的新 EDC 页；点击激活该 EDC 页可正常渲染与时间重算，曲线数值与在甲源前台桌面创建的结果逐点一致。
3. **显式传入选区与只算不建页**：传入显式 `selections` 且 `register=False` 时，不改动 `PageSelections`，不向任何数据源登记页面，`outcome.to_dict(include_curves=True)` 可直接 `json.dumps()` 且数值与建页一致。
4. **错误路径与边界**：`source_id` 与 `page_id` 归属冲突、不存在的 `page_id`、正在关闭的源、主页处于 2D 切片态、空选区、越界/全 NaN 选区，一律返回 `ok=False` 与对应 `error_code` / `error_message`，不触发 `_show_message()`，不建半成品页，不改变当前活动源、活动页与焦点。

## 实施顺序与验收命令

1. **纯计算与结果契约**：新增 `bandscope/processing/edc_operation.py`，将原 `edc_integration.py` 的无窗口掩膜/重放/积分/组装逻辑迁入，新增 `tests/processing/test_edc_operation.py` 并验证通过。
2. **应用入口与只读源快照**：新增 `bandscope/app/analysis_operations.py`，实现目标解析、按页读取 `PageSelections`、活动源/非当前页/非活动源只读来源准备、结果按源登记与 `EdcAnalysisOutcome` 摘要；按需微调 `source_workspace.py` 的非活动会话登记与非激活加页行为。
3. **桌面薄适配与重算去副作用**：重构 `bandscope/app/edc_integration.py` 让 `_create_edc_result_from_selections()` 委托给 `run_selection_edc(..., activate=True, commit_active_edits=True)`，清理 `_recompute_edc_time_curves()` 对 `self.rotation_angle` 的临时改写；核对既有 `test_edc_integration.py` 全部通过。
4. **跨页/跨源集成验收与回归**：新增 `tests/integration/test_edc_analysis_operation.py` 验收桌面一致性、跨页/跨源定向登记与错误路径；执行定向、相邻与全量回归，同步更新 [模块地图](../architecture/repository-map.md) 与本文验收记录。[开发与测试](../development/testing.md)

实施后从仓库根目录执行以下命令：

```powershell
python -m unittest tests.processing.test_edc tests.processing.test_edc_operation -v
python -m unittest tests.integration.test_edc_integration tests.integration.test_edc_analysis_operation -v
python -m unittest tests.integration.test_multi_region_interaction tests.integration.test_source_workspaces tests.core.test_page_selections tests.integration.test_refresh_target_gating tests.integration.test_view_recipe_roundtrip -v
python -m unittest discover -s tests -t . -v
```

真实窗口验收（实施完成后按需补跑，未执行须如实标注）：使用 `.local/data/WSe2_step.npz` 运行既有 [多选区 EDC 验收脚本](../../scripts/validation/verify_multi_region_edc.py) 复核桌面链路无回退，并在实窗双源场景下复核后台源定向生成 EDC 后切回展示与时间重算。
## 实施与验收记录（2026-12-11）

**状态：已实施，改动未提交。** MCP 协议服务、传输与工具注册表按「本轮不做」未实现。

### 落地内容

| 范围 | 文件 | 说明 |
| --- | --- | --- |
| 纯计算（新增） | `bandscope/processing/edc_operation.py` | 零 Qt：`EdcSelectionInput` / `EdcPreparedSource` / `EdcOperationError`（10 个稳定错误码）/ `EdcOperationResult`（含 `to_summary_dict()`）、`compute_edc_from_prepared_source()`，以及 `spatial_source_from_context` / `replay_axis_source_crops` / `integrate_source_selection` / `build_time_metadata` / `freeze_edc_source` / `source_scope_metadata` 等共享辅助。子进程核对导入后 `sys.modules` 不含 PyQt5 / vtk。 |
| 应用入口（新增） | `bandscope/app/analysis_operations.py` | `EdcAnalysisRequest` / `EdcAnalysisOutcome`（`to_dict(include_curves=)`）、`run_selection_edc()`；目标解析（`source_id` / `page_id` / 归属反查 / 冲突与关闭校验）、按页读 `PageSelections`（旧替身回退）、`_SourceRuntimeView` 只读来源视图（活动源读窗口、非活动源读 `session.state`，共享计算后端与旋转缓存）、按归属登记（非活动源走 `_add_page_to_session()`；活动源按 `activate` 走 `_publish_result_page()` 或静默加页）。 |
| 桌面适配（改写） | `bandscope/app/edc_integration.py` | `_create_edc_result_from_selections()` 保持原签名，改为提交浮窗编辑后以 `activate=True, commit_active_edits=True` 调统一入口，失败仍弹既有提示；`_recompute_edc_time_curves()` 把冻结角度显式写进来源页参数并传给来源准备，不再临时改写 `self.rotation_angle`（去掉 `finally` 还原）。原私有 `_edc_curve_metadata` / `_edc_selection_title` / `_edc_number_text` / `_edc_source_scope_metadata` 迁入纯计算模块（仓库内无其它调用方）。 |
| 共享宿主（最小扩展） | `bandscope/app/source_workspace.py` | `_register_page_with_session()` 在后台静默加页时不再把 `session.target_page_id` 改成新页；新增 `_add_page_inactive_to_active_session()`。`refactored_app.py` 与 `time_interval_integration.py` 未改。 |
| 测试 | `tests/processing/test_edc_operation.py`（新增 25 项）、`tests/integration/test_edc_analysis_operation.py`（新增 9 项） | `tests/integration/test_edc_integration.py` 断言未改。 |
| 文档 | `docs/architecture/repository-map.md`、`docs/plans/README.md` | 新模块说明与状态索引已同步。 |

### 与计划的偏差

1. 非当前页的旋转角解析里，`spec.params["source_3d"]["rotation_angle"]` 只对非轴积分页生效。宿主的 `_rotation_angle_for_spec()` 对轴积分页不读 `source_3d`，按该页自己的角度重建；照计划字面顺序会让非当前轴积分页按冻结快照的创建角度重建，与桌面结果不一致。
2. 桌面与直接调用的一致性断言里，`edc_source` 逐项比较时去掉 `params.control_state`。两次执行之间来源页被切走，控件态随落盘刷新；冻结快照里的控件态只在缺少 `time_interval` 时作为旧字段回退（`_legacy_time_interval`），不参与数据计算。其余字段（页面类型、数据域、角度、时间区间、切片与裁剪参数）完全一致。
3. `tests/integration/test_rotated_edc.py` 的宿主替身改为遵循 `source_rotation_angle`（与宿主 `_rotation_angle_for_spec()` 同一契约），断言未改：重算不再临时改写窗口角度后，替身需要按显式角度重建。
4. 跨页 / 跨源集成用例没有覆盖「全 NaN 选区」（合成数据无 NaN），该错误码由纯计算单测覆盖；实窗用例覆盖越界选区。

### 验收结果

- 纯计算：`python -m unittest tests.processing.test_edc tests.processing.test_edc_operation` → 44 项 OK。
- EDC 集成：`tests.integration.test_edc_integration tests.integration.test_edc_analysis_operation tests.integration.test_rotated_edc` → 39 项 OK（既有 22 项断言未改）。
- 相邻：`test_multi_region_interaction`、`test_source_workspaces`、`test_page_selections`、`test_refresh_target_gating`、`test_view_recipe_roundtrip` → 90 项 OK。
- 全量：`python -m unittest discover -s tests -t . -v` 按目录分段后台执行（日志在 `.local/logs/regression-*.log`）→ 3452 项全部 OK（core 248、processing 158、rendering 213、ui 685、exporting 392、extensions 517、plugins 185、updates 86、release 13、integration 955；integration 在补入最后一项用例后单独重跑一次，日志 `regression-integration-final.log`）。
- 真实窗口：`scripts/validation/verify_multi_region_edc.py .local/data/WSe2_step.npz` 已执行（本机 Qt `windows` 平台、真实 VTK 窗口）→ 57/58 项通过。唯一失败项「3D 多盒 EDC 比较页」为等待超时：脚本累计创建的结果页达到 6 个视图上限，页面已生成但未打开。把 `bandscope/app/edc_integration.py` 临时换回改动前的实现复跑，结果完全相同（57/58、同一失败项与同一提示），确认与本次改动无关。报告与截图在 `.local/outputs/multi-region-edc/`，改动后的报告另存为 `report-after-change.json`。自动截图与数值断言不代表人工视觉复核。
- 未执行：实窗双源场景下后台源定向生成 EDC 后切回展示与时间重算的验收脚本未编写；维护者人工视觉复核未执行。

