# 方向 D · 结果页的显示与导出（首期：1D 曲线结果页）

按页型逐步收拢结果页的画面显示、出版图导出与数值／表格导出规则，让同一份结果在屏幕画布、出版图片与导出数据文件中的坐标语义、坐标范围、翻转方向与逐点数值保持一致，并提供无弹窗、可定向到任意数据源与页面的程序导出入口。日期：2026-12-11；状态：已实施（2026-12-11），改动未提交；实施与验收记录见文末「实施与验收记录」。[解耦总计划](decoupling-roadmap.md)

## 按页型分期路线

| 批次 | 覆盖页型 | 定位与衔接 |
| --- | --- | --- |
| **首期（本轮）** | **1D 曲线结果页**：`edc_curve`、`curve_comparison_1d`、`log_curve`、`energy_dos`、`slice_dos`、`plugin_curve`（含叠加 `crop_regions` 裁剪／裁空） | 紧承方向 C 的选区 EDC 产出，把「C 计算并登记 → D 统一显示与导出（画面 / 出版图 / 数据文件）」串成完整闭环，同时沉淀页型契约模板供后续批次复用。 |
| 二期（后续） | **2D 切片／积分／二阶导与路径切片页**：`axis_integral`、`axis_integral_crop`、`second_derivative`（2D）、`home`（2D 切片态）、`path_slice` | 收拢 `VisualEngine.render_2d_slice` 与 `publication_export._freeze_2d` 的重复投影与翻转逻辑；统一 ROI 紧凑域与完整域的坐标范围口径；统一 `axis_integral_crop` 旧键 `k` 与 `crop_regions` 键 `kx`/`ky`；收口 `home` 2D 切片态的数据导出。 |
| 三期（后续） | **3D 体数据与瀑布图派生页**：`home`（3D）、`second_derivative`（3D）、`plugin_derived`（waterfall） | 与 VTK 离屏场景／Blender 导出及方向 E（插件派生宿主）衔接。 |

## 现状与本轮缺口

方向 A 已将框选状态沉淀为脱离 Qt 的 `PageSelections`，方向 B 已收口四步视图切换时序与 `RefreshTarget` 晚到拦截，方向 C 已建立零 Qt 的选区 EDC 纯计算与多源无弹窗分析入口 `run_selection_edc()`。[方向 A 子计划](source-page-state.md) · [方向 B 子计划](view-switching-and-refresh.md) · [方向 C 子计划](analysis-operations-and-edc.md)

核对现行源码后，1D 曲线结果页在**屏幕显示、出版图导出、数据导出**三路之间存在以下 6 处耦合与口径分叉：

| 事项 | 现状归属与已核实问题 | 本轮判据 |
| --- | --- | --- |
| 三路出口各拼各的，无单一 1D 模型 | 画面（`_render_1d_plot` / `_render_1d_comparison_plot`）、出版图（`_freeze_1d` / `_freeze_1d_comparison` + `render_1d` / `curve_renderer.render_presentation`）与数据导出（`_build_export_payload` 下 8 个 1D 分支 + `export_cropped_context` + `_save_tabular_to_path`）各自实现升序排列、轴标签推断、翻转判定、基准曲线标识与导出字典拼装。[主窗口](../../bandscope/app/refactored_app.py) · [出版快照](../../bandscope/exporting/publication_export.py) · [1D 出版渲染](../../bandscope/exporting/curve_renderer.py) · [裁剪模型](../../bandscope/core/crop_model.py) | 抽出零 Qt 的 `Result1DModel` 作为 1D 结果页的唯一规范模型，画面渲染、出版图冻结与数据导出全部从同一模型取值，不再各自猜测规则。 |
| 横轴语义、诚实标签与 E 轴翻转分叉 | ① 画面在 `edc_operation.py` 与 `energy_dos` / `edc_curve` 上下文硬编码 `xlabel = "Energy (eV)"`，即使 E 轴为索引坐标（如真实数据 `WSe2_step.npz`）或无单位文件坐标也照样显示 `"Energy (eV)"`；而出版图 `_resolve_xlabel()` 诚实输出 `"E (index)"` 或 `"E"`，画面与出版图标签不一致。② 画面 `_render_1d_plot` 用 `"energy" in xlabel.lower()` 判翻转，出版图 `_context_xlabel_axis_key` 用 `"energy" in text or text.startswith("e")`，一旦标签改为诚实的 `"E (index)"` / `"E"` 两边立即分叉。③ 多条 EDC 取对数后，`_get_log_curve_context` 把 `comparison_kind` 覆写为 `"log_curve"`，导致画面 `_render_1d_comparison_plot` 与出版图 `_freeze_1d_comparison`（只认 `{"energy_dos", "edc_curve"}`）对**单条 EDC 对数页**翻转 E 轴，对**多条 EDC 对数页**却不翻转。④ `curve_renderer.py` 在 `x_reverse` 与 `flip_axis == "x"` 同时存在时先后各调一次 `invert_xaxis()`，且 `nice_ticks` 在第二次翻转之前已定死。[EDC 操作](../../bandscope/processing/edc_operation.py) · [主窗口 1D 渲染](../../bandscope/app/refactored_app.py) · [出版快照](../../bandscope/exporting/publication_export.py) · [1D 出版渲染](../../bandscope/exporting/curve_renderer.py) | 由 `Result1DModel` 显式携带 `x_axis_key` 与 `source_curve_kind`；画面与出版图共用同一诚实标签函数（无单位不编造、索引标 `index`、仅时间轴缺省 `fs`）；单／多曲线及单／多曲线对数页统一按 `display_e_flip and x_axis_key == "E"` 判定 E 轴镜像；`curve_renderer.py` 先合成最终方向 `bool(x_reverse) ^ (flip_axis == "x")` 再格式化刻度，不双重反转。 |
| ROI 作用域下画面／出版图与数据导出范围不一致 | `energy_dos`（`_get_energy_dos_context` vs `_build_energy_dos_export_payload`）与旧版矩形 `edc_curve`（`_build_edc_curve_context_from_params` vs `_build_edc_export_payload`）在 ROI `ScopedDataVolume` 下，画面和出版图把能量数组保持为完整 `coords["E"]` 并在 ROI 外补 `0`，但数据导出按 `descriptor.spatial_slices[2]` 截成紧凑 ROI 域。同一页在画面、出版图与数据文件中的 E 范围和点数完全不同。[主窗口](../../bandscope/app/refactored_app.py) | ROI 作用域下的 1D 能量曲线在计算上下文阶段即输出作用域内的有效能量坐标与强度（与选区 EDC 现行口径一致，不在 ROI 外捏造零值平台），三路天然同域、同点数、同数值。 |
| 1D 页叠加裁剪／裁空后导出与画面脱节 | `export_cropped_context` 对 `view == "1d"` 仅按 `"energy" in xlabel.lower()` 决定坐标键名，诚实标签 `"E (index)"`、`"E"` 或插件动量轴都会被错写成 `"time"`；对可导出的多选区 EDC 比较页叠加 `crop_regions` 后直接抛 `ValueError("比较页暂不支持数据导出。")`；对单选区 EDC 叠加 `crop_regions` 后丢失 `index_bounds`、`energy_range`、`source_rotation_angle` 等冻结元数据。[裁剪模型](../../bandscope/core/crop_model.py) · [主窗口导出](../../bandscope/app/refactored_app.py) | 裁剪／裁空后的 1D 单曲线与多选区 EDC 比较页均经 `Result1DModel` 导出：键名按 `x_export_key` 准确输出、多选区比较页支持裁剪后按 `E_i`/`intensity_i` 导出、NaN 置空与坐标范围同步反映在画面和文件中、单／多选区冻结元数据不丢失。 |
| 非 EDC 对数页导出误回退与非时间扫描轴表格匹配隐患 | ① 非 EDC 来源（如 `energy_dos`、`slice_dos`）创建的 `log_curve` 页在 `_build_export_payload` 中落入 `else` 分支，导出未取对数的 `energy_dos` 原始值，与画面显示的 `log10(Intensity)` 矛盾（注意现有 `tests/integration/test_edc_snapshot_export.py::test_non_edc_pages_keep_existing_payload_routing` 用不含 `base_curve` 的空 `dos-log` 锁住了旧路由，本轮需明确区分带 `base_curve` 的真实对数页与无曲线退化桩并更新对应断言）。② 非时间扫描轴的 `slice_dos` 导出不含 `time` 键，`_save_tabular_to_path` 的 `_match_1d_axis` 退化为按长度匹配首个 1D 数组；当扫描点恰好为 2 个时可能误匹配 `scan_range` 或 `scan_indices`。[主窗口导出](../../bandscope/app/refactored_app.py) · [EDC 快照导出测试](../../tests/integration/test_edc_snapshot_export.py) | 携带 `base_curve` 的 `log_curve` 页一律按屏幕展示的对数曲线导出（EDC 对数页保持既有 `E_i`/`intensity_i` 与冻结范围格式；非 EDC 单曲线对数页导出对应轴键与对数强度）；表格写出支持显式主坐标键 `primary_x_key`，不再仅靠长度猜轴。 |
| 导出入口写死活动页／实时控件并伴随弹窗 | `export_current_result()` 与 `capture_snapshot(window)` 固定读取 `left_workspace.current_spec()`、`core.coords`、`timeline_bar.switch_flip` 等活动源实时控件并弹出文件框／消息框，无法对方向 C 刚生成的同源非当前页或后台数据源 1D 结果页执行无弹窗定向导出，也不便于接入 MCP 导出工具。[主窗口导出](../../bandscope/app/refactored_app.py) · [出版快照](../../bandscope/exporting/publication_export.py) | 提供统一无弹窗 1D 导出入口 `export_1d_result(host, request)`（复用方向 C 的目标寻址与只读源视图 `_SourceRuntimeView`），支持按 `(source_id, page_id)` 定向导出数据文件（`.mat`/`.npz`/`.csv`/`.txt`）与出版图（`.png`/`.pdf`/`.svg`/`.ai`），永不切源、不抢焦点、不弹窗；桌面 1D 导出与快照捕获瘦身为薄适配层。 |

**本轮不做：**
- 不改动 2D 切片／轴积分／2D 二阶导／路径切片（归属方向 D 二期）以及 3D 体渲染／Blender 导出／`plugin_derived` 瀑布图（归属方向 D 三期与方向 E）；
- 不实现 MCP 协议传输层或工具注册表（本轮交付稳定的无弹窗程序导出接口与 JSON 摘要契约，供后续 MCP 导出工具直接复用）；
- 不改出版图导出对话框的交互布局与既有 1D 外观样式字段（`Figure1DPresentation` schema 保持向后兼容）；
- 不开放非 EDC 普通叠加比较页（手工复制粘贴生成的非 `per_curve` 比较页）的数据导出策略，沿用既有「仅允许导出图片，不导出叠加数据」边界。

## 目标契约与接入范围

### 1. 零 Qt 的 1D 结果显示与导出契约：`bandscope/core/result_1d.py`（新增）与 `bandscope/core/axis_units.py`

先把纯函数 `axis_label()` 从 `bandscope/exporting/publication_models.py` 下沉到 `bandscope/core/axis_units.py`（`publication_models.py` 保留同名重导出，消除 `core → exporting` 反向依赖），再在 `bandscope/core/result_1d.py` 建立零 Qt、零主窗口依赖的 1D 规范模型：

- **值对象**：
  - `CurveSeries1D`（不可变）：`curve_id: str`、`label: str`、`source_title: str`、`x_raw: np.ndarray`（一维 `float64`，只读，保持原始坐标排列）、`y_raw: np.ndarray`（一维 `float64`，只读，保留 NaN 间隙）、`palette_slot: int`、`is_base: bool`、`metadata: Mapping[str, Any]`（冻结选区范围、`index_bounds`、`crop_rect`、时间元数据等）。
  - `Result1DModel`（不可变）：
    - 身份与视图：`page_id: str`、`page_kind: str`、`view: str`（`"1d"` / `"1d_comparison"`）、`title: str`、`source_curve_kind: Optional[str]`（保留源曲线语义如 `"edc_curve"` / `"energy_dos"` / `"slice_dos"`，经 `log_curve` 变换后不丢失）；
    - 坐标与显示规则：`x_axis_key: Optional[str]`（`"E"` / `"delay"` / `"X"` / `"Y"` / 自定义轴名）、`x_export_key: str`（数值与表格导出的主坐标键，如 `"E"`、`"time"`、`"scan_coordinates"` 或插件轴首词）、`xlabel: str`、`ylabel: str`、`flip_x: bool`；
    - 科学曲线：`curves: tuple[CurveSeries1D, ...]`；
    - 导出契约：`exportable_data: bool`、`allow_tabular: bool`、`export_layout: str`（`"single"` / `"indexed"` / `"unsupported"`）、`export_dialog_title: str`、`default_export_name: str`、`extra_metadata: Mapping[str, Any]`（`source_rotation_angle`、`crop_range`、`erase_range`、时间／扫描元数据、作用域元数据等）。
    - `to_summary_dict() -> dict`：纯 JSON 可序列化摘要（`page_id`、`page_kind`、`view`、`title`、`x_axis_key`、`x_export_key`、`xlabel`、`ylabel`、`flip_x`、`exportable_data`、`curves` 逐条包含 `curve_id`/`label`/`point_count`/`finite_count`/`x_range`/`y_range`）。
- **唯一纯规则函数**：
  - `ascending_xy(x, y) -> tuple[np.ndarray, np.ndarray]`：降序横轴按对翻转成升序，供屏幕显示与出版图共用。**不变式**：数值导出写 `x_raw` / `y_raw`（保持原始坐标排列，不因 E 翻转重排数组），屏幕与出版图绘制 `ascending_xy(x_raw, y_raw)` 并通过轴限反转呈现 `flip_x`；任一有限采样点 `(x_i, y_i)` 在三路中逐点一一对应，极值范围与 NaN 位置完全一致。
  - `resolve_1d_axis_key(context, *, spec=None) -> Optional[str]`：按优先级解析：① `context["x_axis_key"]`；② 已知页型或源类型（`edc_curve` / `energy_dos` → `"E"`；`slice_dos` → `"delay"`）；③ 兼容历史／外部上下文按 `xlabel` 语义解析（`energy` / 单独 `e` / `e (...)` → `"E"`，`delay`/`time` → `"delay"`，`kx` → `"X"`，`ky` → `"Y"`）。
  - `resolve_1d_xlabel(x_axis_key, raw_xlabel, *, coord_sources=None, coord_units=None, axis_assignment=None) -> str`：当来源具备坐标来源／单位元数据时，一律通过 `axis_units.axis_label()` 诚实生成（非时间扫描轴使用 `axis_assignment.display_scan_name` 且不套默认 `fs`；索引坐标带 `(index)`；无单位文件坐标不编造单位）；当来源缺少坐标元数据（如脱离数据源的历史冻结快照或轻量单元测试桩）时回退 `raw_xlabel`。
  - `should_flip_1d_x(x_axis_key, *, display_e_flip: bool) -> bool`：唯一翻转判据——`bool(display_e_flip) and x_axis_key == "E"`。
  - `build_result_1d_model(spec, context, *, coord_sources=None, coord_units=None, axis_assignment=None, display_e_flip=False, scope_metadata=None, time_metadata=None, default_export_name=None, export_dialog_title=None) -> Result1DModel`。
  - `build_1d_data_export_payload(model: Result1DModel) -> tuple[dict, Optional[str]]`：返回 `(export_data, primary_x_key)`。
    - 1D 曲线坐标与强度统一以 `float64` 写入 `.mat`/`.npz`（避免 `float32` 截断导致定标能量或高动态范围强度与画面／出版图漂移），既有整数索引元数据保持 `int32`；
    - 保持既有单曲线键名（`E` / `time` / 插件轴键 + `intensity`）、多选区 EDC 及 EDC 对数页键名（`E_1`/`intensity_1`… + `index_bounds_i`/`kx_range_i`/`ky_range_i`/`energy_range_i`/`crop_rect_i`/`source_t_*_i` + `source_rotation_angle`）以及 `source_scope_metadata` 向后兼容；
    - 叠加 `crop_regions` 时，单曲线保留上述元数据并附带 `crop_range`（及可选 `erase_range`），多选区 EDC 同样走 `indexed` 布局并附带裁剪／裁空范围，不再误报错。
  - `build_1d_publication_payload(model: Result1DModel) -> dict`：直接产出 `PublicationSnapshot.payload`（`view == "1d"` 含 `curve`、`title`、`xlabel`、`ylabel`、`flip_axis`；`view == "1d_comparison"` 含 `curves`、`title`、`xlabel`、`ylabel`、`comparison_kind`、`flip_axis`），对所有曲线统一使用 `ascending_xy` 与 `flip_axis = "x" if model.flip_x else None`。

### 2. 脱离主窗口的纯数据／表格写出模块：`bandscope/exporting/tabular_export.py`（新增，零 Qt）

把现散落在 `My3DAnalyzer` 中的静态写出方法抽离到零 Qt 模块：

- 迁出 `save_dict_to_path(path, data_dict, *, primary_x_key=None)`、`save_tabular_to_path(path, export_data, *, primary_x_key=None)`、`find_tabular_primary(export_data)`、`match_1d_axis(export_data, length, prefer, exclude=())`、`write_curve(...)`、`write_matrix(...)`、`sanitize_save_path(path, selected_filter)`；
- 当调用方传入 `primary_x_key` 且该键在 `export_data` 中是长度匹配的 1D 数组时，表格写出直接使用该键（彻底消除非时间扫描轴在 2 点扫描时撞上 `scan_range` / `scan_indices` 的隐患）；同时采用原子写入（临时文件完成后替换目标文件），与出版图 `save_figure` 的失败不损旧文件语义保持一致；
- `My3DAnalyzer` 保留原静态方法名（`_save_dict_to_path`、`_save_tabular_to_path`、`_find_tabular_primary`、`_match_1d_axis`、`_sanitize_save_path` 等）直接转发，确保既有 `tests/integration/test_tabular_export.py` 等测试零破坏。

### 3. 三路出口收拢到 `Result1DModel`

- **选区 EDC 来源元数据补齐（`bandscope/processing/edc_operation.py` 与 `bandscope/app/analysis_operations.py`）**：
  - `EdcPreparedSource` 新增可选字段 `coord_sources: Mapping[str, str] = field(default_factory=dict)` 与 `coord_units: Mapping[str, Optional[str]] = field(default_factory=dict)`；
  - `compute_edc_from_prepared_source` 在保留 `curve["xlabel"] = "Energy (eV)"`（兼容既有测试与旧快照）的同时，增补 `x_axis_key: "E"`，并在 `page_params` 中冻结 `source_coord_sources` / `source_coord_units`（仅在提供时写入），使离线或源关闭后的 EDC 快照在画面与出版图中依然使用同一诚实轴标签。
- **画面渲染与上下文一致性（`bandscope/app/refactored_app.py`）**：
  - `_get_energy_dos_context` 与 `_build_edc_curve_context_from_params`：当 `raw_data` 为非完整 ROI `ScopedDataVolume`（或 `data_3d` 为非完整 `ScopedSpatialArray`）时，直接输出 `coords["E"][descriptor.spatial_slices[2]]` 与 `compact_intensity`，不再把能量数组补零扩成完整长度；并显式写入 `"x_axis_key": "E"`；
  - `_get_log_curve_context`：保留 `source_curve_kind = spec.params.get("comparison_kind")` 与 `x_axis_key`（多曲线对数页不再丢失源曲线是否为能量轴的信息）；`_apply_log_to_current_curves` 同步保留 `source_coord_sources` / `source_coord_units` 与 `x_axis_key`；
  - `_render_1d_plot` 与 `_render_1d_comparison_plot`：支持直接消费 `Result1DModel`（传旧 `dict` 时自动经 `build_result_1d_model` 规范化，兼容 `test_e_axis_flip.py` 等轻量调用），移除重复的 `"energy" in xlabel.lower()`、硬编码 `comparison_kind` 集合与私有 `_ascending_curve_data` 分叉；
  - `_build_export_payload`：全部 1D 页型（`edc_curve`、`curve_comparison_1d`、`log_curve` 含真实 `base_curve`、`energy_dos`、`slice_dos`、`plugin_curve`，无论是否带 `crop_regions`）统一先算上下文（或读取冻结快照）→ 构 `Result1DModel` → 调 `build_1d_data_export_payload()`，同时把 `primary_x_key` 传给表格写出。
- **出版图冻结与 1D 渲染修复（`bandscope/exporting/publication_export.py`、`curve_renderer.py`）**：
  - `_freeze_1d` 与 `_freeze_1d_comparison` 改为构造／复用 `Result1DModel` 后调用 `build_1d_publication_payload(model)`，彻底消除与主窗口的标签、升序与翻转分叉；冻结 EDC／对数页若自带 `source_coord_sources`/`source_coord_units` 则优先使用该页冻结元信息而非当前活动源；
  - `curve_renderer.py::render_presentation`：把 `flip_axis` 合并进坐标轴方向循环，改为 `inverted = bool(p.figure.get(f"{name}_reverse", False)) ^ (flip_axis == name)`，在设置 `xlim`/`ylim` 与反转之后再调用 `nice_ticks` 与 `_apply_formatter`，并在绘制参考注记后保持同一 `xlim`/`ylim`（不再次 `invert_*axis()`），彻底消除双重翻转与刻度错位。
- **裁剪纯函数补齐（`bandscope/core/crop_model.py`）**：
  - `export_cropped_context` 对 `view == "1d"` 复用 `resolve_1d_axis_key` 确定主坐标键（识别 `"E"` / `"delay"` / `"X"` / `"Y"` / 插件轴键，不再把 `"E (index)"` 错写成 `"time"`）；对 `view == "1d_comparison"` 在 `x_match_policy == "per_curve"` 时按 `E_i` / `intensity_i` 导出，非 `per_curve` 比较页仍维持原报错。

### 4. 无弹窗定向 1D 导出入口：`bandscope/app/result_export_operations.py`（新增）

复用方向 C 的多源目标寻址与只读源视图，不复制第二套会话查找逻辑（将 `bandscope/app/analysis_operations.py` 中的 `_Target`、`_SourceRuntimeView`、`_resolve_target` 提取或开放为 `bandscope/app/` 内部共享辅助，如 `bandscope/app/source_target.py` 或同模块公开辅助函数）：

- **请求与返回契约**：
  - `Result1DExportRequest`（不可变）：
    - `source_id: Optional[str] = None`、`page_id: Optional[str] = None`（同方向 C 寻址规则：缺省指当前源当前页，单传 `page_id` 反查归属源）；
    - `output_path: str`（目标文件路径）；
    - `kind: str = "data"`（`"data"` 导数据文件，`"figure"` 导出版图）；
    - `fmt: Optional[str] = None`（缺省从 `output_path` 后缀推断；`"data"` 支持 `mat`/`npz`/`csv`/`txt`，`"figure"` 支持 `png`/`pdf`/`svg`/`ai`）；
    - `display_e_flip: Optional[bool] = None`（`None` 时：活动源当前页读 `timeline_bar.switch_flip`，非当前页／非活动源读该页 `control_state` 落盘的翻转态，缺省 `False`）；
    - 出版图可选参数：`style_id: Optional[str] = None`、`overrides: Optional[Mapping[str, Any]] = None`、`output_options: Optional[OutputOptions] = None`、`presentation: Optional[Any] = None`。
  - `Result1DExportOutcome`（不可变）：
    - `ok: bool`、`source_id: Optional[str]`、`page_id: Optional[str]`、`page_kind: Optional[str]`、`kind: str`、`fmt: Optional[str]`、`output_path: Optional[str]`、`model_summary: Optional[dict]`、`error_code: Optional[str]`、`error_message: str`；
    - 稳定错误码：`source_not_found`、`source_closing`、`page_not_found`、`source_page_mismatch`、`unsupported_page_kind`、`unsupported_format`、`empty_result`、`export_not_allowed`、`source_unavailable`、`render_failed`、`io_error`；
    - `to_dict() -> dict`：纯 JSON 可序列化字典，供程序调用与后续 MCP 工具直接返回。
- **执行入口 `export_1d_result(host, request: Result1DExportRequest) -> Result1DExportOutcome`**：
  1. 解析目标 `(source_id, session, spec, is_active_source, is_current_page)`，校验页型属于 1D 曲线结果页（`edc_curve`、`curve_comparison_1d`、`log_curve`、`energy_dos`、`slice_dos`、`plugin_curve`）；
  2. 在目标只读源视图 `_SourceRuntimeView` 上计算渲染上下文（不切前台源、不改活动页、不碰实时渲染面；对无源冻结 EDC／对数／插件曲线快照允许无 `raw_data` 直接计算）；若 `crop_empty` 返回 `empty_result`；
  3. 组装唯一的 `Result1DModel`；
  4. `kind == "data"`：校验 `model.exportable_data` 与表格支持（如多曲线 `indexed` 布局不支持 `.csv`/`.txt` 时返回 `unsupported_format`），通过 `build_1d_data_export_payload(model)` + `tabular_export.save_dict_to_path(..., primary_x_key=...)` 原子落盘；
  5. `kind == "figure"`：通过 `build_1d_publication_payload(model)` 构造 `PublicationSnapshot`，再调用 `publication_export.render_and_save()` 原子出图；
  6. 失败一律返回 `ok=False` 与对应错误码，永不弹窗、不留损坏文件。
- **桌面薄适配**：`My3DAnalyzer.export_current_result()` 的 1D 路径与 `publication_export.capture_snapshot()` 的 1D 路径复用同一 `Result1DModel` 构建逻辑，确保桌面操作与无弹窗程序调用逐点一致。

### 5. 共享文件与协作边界

| 范围 | 文件 | 职责与边界 |
| --- | --- | --- |
| 纯 1D 契约与轴标签（新增／小改） | `bandscope/core/result_1d.py`、`bandscope/core/axis_units.py` | 零 Qt 的 `CurveSeries1D` / `Result1DModel`、唯一标签／升序／翻转／数据与出版载荷组装；`axis_label` 下沉到 `axis_units.py` |
| 纯数据写出（新增） | `bandscope/exporting/tabular_export.py` | 零 Qt 的 `.mat`/`.npz`/`.csv`/`.txt` 原子写出与显式主坐标键表格匹配 |
| 无弹窗定向 1D 导出（新增） | `bandscope/app/result_export_operations.py`（及可选共享辅助 `bandscope/app/source_target.py`） | `Result1DExportRequest` / `Result1DExportOutcome` / `export_1d_result()`，复用方向 C 多源目标解析与 `_SourceRuntimeView` |
| 出版导出与渲染（主责） | `bandscope/exporting/publication_models.py`、`publication_export.py`、`curve_renderer.py` | 重导出 `axis_label`、1D 快照委托 `Result1DModel`、修复 `curve_renderer` 反转与刻度顺序 |
| 裁剪与 EDC 元数据（共享） | `bandscope/core/crop_model.py`、`bandscope/processing/edc_operation.py`、`bandscope/app/analysis_operations.py` | `export_cropped_context` 1D 轴键与多选区兼容；`edc_operation` 增补可选 `x_axis_key` 与坐标来源／单位快照；复用目标寻址辅助 |
| 主窗口适配（共享） | `bandscope/app/refactored_app.py` | 1D 画面渲染／ROI 紧凑上下文／对数页源语义／1D 数据导出路由收拢到 `Result1DModel`，保留静态表格方法兼容转发；按 [模块地图](../architecture/repository-map.md) 协调修改 |
| 测试（新增 + 同步回归） | `tests/core/test_result_1d.py`、`tests/exporting/test_tabular_export.py`、`tests/integration/test_result_1d_consistency.py`、`tests/integration/test_result_1d_export_operations.py`、`tests/integration/test_edc_snapshot_export.py` | 纯模型单测、纯表格写出单测、三路一致性集成测试、跨源无弹窗导出闭环测试与旧路由断言更新 |
| 文档（实施后更新） | `docs/architecture/repository-map.md`、`docs/plans/result-display-and-export.md`、`docs/plans/README.md` | 实施后补录新模块与验收结果 |

实施前先运行 `git status --short` 核对工作区已有改动（当前工作区同时存在方向 A、B、C 的未提交改动），严禁覆盖其他任务成果。

## 独立验收

### 一、零 Qt 的 1D 模型与纯数据写出可脱离窗口独立验证

1. 新增 `tests/core/test_result_1d.py`（不导入 Qt、不创建 `QApplication`，子进程核对 `sys.modules` 不含 `PyQt5` / `vtk`）：
   - 覆盖全部 6 类 1D 页型（`edc_curve`、`curve_comparison_1d`、`log_curve` 单／多曲线、`energy_dos`、`slice_dos`、`plugin_curve`）以及叠加裁剪／裁空后的上下文；
   - 验证坐标来源诚实标签：有显式单位（如 `eV` / `ps` / `K`）、无单位文件坐标（不编造单位）、索引回退（标 `(index)`）、时间轴缺单位默认 `fs`、非时间扫描轴使用真实扫描名且不套 `fs`；
   - 验证降序 E 轴：`x_raw`/`y_raw` 保持原始排列用于数值导出，出版载荷按 `ascending_xy` 升序排列且任一 `(x_i, y_i)` 与原始数组逐点对应；
   - 验证 `flip_x`：仅 `x_axis_key == "E"` 且 `display_e_flip=True` 时翻转，对单曲线 EDC、多曲线 EDC、单曲线 EDC 对数页、多曲线 EDC 对数页与 `energy_dos` 全部一致，对 `slice_dos` 与动量轴 `plugin_curve` 永不翻转；
   - 验证 `Result1DModel.to_summary_dict()` 可直接 `json.dumps()`。
2. 新增 `tests/exporting/test_tabular_export.py`（零 Qt）：
   - 验证 `.mat`/`.npz`/`.csv`/`.txt` 原子写出（写入失败不破坏已有旧文件）；
   - 验证显式 `primary_x_key`：非时间扫描轴 `slice_dos` 恰好只有 2 个扫描点且同时含 `scan_coordinates`、`scan_range`、`scan_indices`（均为长度 2）时，`.csv`/`.txt` 首列严格写出 `scan_coordinates` 而非 `scan_range` 或 `scan_indices`；
   - 验证既有 `tests/integration/test_tabular_export.py` 原样通过。

### 二、同一 1D 结果在画面、出版图与数据文件中的坐标、范围与数值一致

新增 `tests/integration/test_result_1d_consistency.py`（使用合成数据与测试主窗口，不依赖 `.local/data/`）：

1. **全 1D 页型三路一致性**：分别构造以下页面——① 索引 E 轴的选区单框 EDC 与多框 EDC 比较页（含降序 E 轴与部分 NaN）；② 单曲线与多曲线 EDC 对数页；③ `energy_dos` 及其对数页（覆盖完整域与非完整 ROI `ScopedDataVolume` 作用域）；④ 非时间扫描轴（温度 `K`，含 2 点边界）的 `slice_dos`；⑤ 动量轴 `plugin_curve`；⑥ 对单框 EDC、多框 EDC 与 `energy_dos` 叠加 `crop_regions` 裁剪／裁空后的页面。
2. 对每一页同时采样三条出口并逐项断言一致：
   - **画面**：`_render_1d_plot` / `_render_1d_comparison_plot` 渲染后的 `ax_2d`——检查 `get_xlabel()`、`get_ylabel()`、`xaxis_inverted()`、曲线条数、每条 `line.get_xdata()` / `line.get_ydata()`（含 NaN 位与范围）；
   - **出版图**：`capture_snapshot` → `render_snapshot`（同时验证默认 `render_1d` 与带 `Figure1DPresentation` 的 `curve_renderer.render_presentation`，包括 `x_reverse=True` 与 `display_e_flip=True` 组合不双重反转且刻度范围一致）——检查 `ax.get_xlabel()`、`ax.get_ylabel()`、`xaxis_inverted()`、每条曲线的 `(x, y)` 数组与画面逐点相等；
   - **数据文件**：导出 `.mat`、`.npz`（单曲线页再加 `.csv`、`.txt`）并从磁盘回读——检查主坐标键名准确、点数与范围与画面／出版图完全一致（特别是 ROI `energy_dos` 不再出现画面满轴补零而导出截断的分裂）、对数页导出的是 `log10` 后的实际曲线值、裁剪／裁空后的 NaN 位置与剩余范围和画面一致、单／多选区 EDC 冻结元数据（`index_bounds`、`kx_range`、`ky_range`、`energy_range`、`source_rotation_angle`、`source_scope_metadata`）完整保留。

### 三、多数据源与非当前页的无弹窗定向导出（衔接方向 C 闭环）

新增 `tests/integration/test_result_1d_export_operations.py`（双合成数据源甲、乙，甲含索引 E 轴，乙含有单位 eV 轴）：

1. **C → D 后台闭环**：在乙源前台停驻时，先通过方向 C 的 `run_selection_edc(window, EdcAnalysisRequest(source_id=甲, page_id=甲页, register=True, activate=False))` 在甲源后台生成单框与多框 EDC 结果页；再调用 `export_1d_result` 对甲源后台 EDC 页分别执行 `kind="data"`（`.npz`/`.mat`/`.csv`）与 `kind="figure"`（`.png`/`.pdf`）：
   - 断言前台始终停在乙源原活动页，焦点、`source_manager.active_id`、乙源页面树与甲源 `target_page_id` 均未改变，不触发 `_show_message()` 或 `QFileDialog`；
   - 切回甲源前台展示该 EDC 页并执行桌面路径导出，断言后台无弹窗导出与前台桌面导出的坐标标签、坐标范围、逐点数值与元数据完全一致。
2. **同源非当前页导出与离线冻结快照导出**：同源停在主页时定向导出后台 1D 页；清空／关闭来源数据后定向导出冻结 EDC 快照与对数快照，验证坐标标签仍按该页冻结的坐标来源元数据输出，不借用当前源。
3. **错误路径与 JSON 摘要**：`source_id`/`page_id` 归属冲突、页面不存在、正在关闭的源、非 1D 页型（如 3D 主页 / 2D 轴积分页）、多曲线页请求 `.csv`/`.txt`、非 EDC 普通叠加比较页请求 `kind="data"`、裁剪置空页，一律返回 `ok=False` 与对应稳定错误码，不弹窗、不留残缺文件；成功与失败结果的 `outcome.to_dict()` 均可直接 `json.dumps()`。

### 四、回归兼容与真实窗口复核边界

- 既有定向与相邻测试通过（`tests/integration/test_edc_snapshot_export.py` 同步更新 `dos-log` 真实对数页导出断言），全量回归通过；
- 真实窗口验收（实施完成后按需补跑，未执行须如实标注）：使用 `.local/data/WSe2_step.npz`（E 轴为索引坐标）验证选区 EDC 页在真实窗口中的屏幕坐标标签、出版图 PNG／PDF 与 `.npz`/`.csv` 回读数值及 E 轴翻转一致，以及双源后台 EDC 无弹窗导出后切回对照。

## 实施顺序与验收命令

1. **纯契约与纯写出层**：将 `axis_label` 下沉到 `bandscope/core/axis_units.py`（`publication_models.py` 重导出），新增 `bandscope/core/result_1d.py` 与 `bandscope/exporting/tabular_export.py`，新增 `tests/core/test_result_1d.py` 与 `tests/exporting/test_tabular_export.py` 并验证通过。
2. **三路出口收拢**：接入 `edc_operation.py`、`crop_model.py`、`publication_export.py`、`curve_renderer.py` 与 `refactored_app.py`（1D 渲染、ROI 紧凑上下文、对数页源语义、1D 数据导出路由与静态写出转发），同步更新 `test_edc_snapshot_export.py` 并补齐 `tests/integration/test_result_1d_consistency.py`。
3. **无弹窗定向 1D 导出入口**：复用方向 C 目标寻址与 `_SourceRuntimeView` 新增 `bandscope/app/result_export_operations.py`，补齐 `tests/integration/test_result_1d_export_operations.py` 验收 C → D 双源闭环与错误码。
4. **回归与文档同步**：跑定向、相邻与全量回归，同步更新 [模块地图](../architecture/repository-map.md)、[计划索引](README.md) 与本文验收记录。[开发与测试](../development/testing.md)

实施后从仓库根目录执行以下命令：

```powershell
python -m unittest tests.core.test_result_1d tests.exporting.test_tabular_export -v
python -m unittest tests.integration.test_result_1d_consistency tests.integration.test_result_1d_export_operations -v
python -m unittest tests.exporting.test_publication_export tests.exporting.test_curve_presentation tests.integration.test_export_payloads tests.integration.test_edc_snapshot_export tests.integration.test_tabular_export tests.integration.test_e_axis_flip tests.integration.test_edc_integration tests.integration.test_edc_analysis_operation tests.core.test_crop_model tests.integration.test_crop_integration -v
python -m unittest discover -s tests -t . -v
```

## 实施与验收记录（2026-12-11）

### 已实施

- **纯契约**：`axis_label` 下沉到 `bandscope/core/axis_units.py`（`publication_models.py` 同名重导出，消除 core → exporting 反向依赖）；新增零 Qt 的 `bandscope/core/result_1d.py`（`CurveSeries1D` / `Result1DModel`、`ascending_xy`、`resolve_1d_axis_key`、`resolve_1d_xlabel`、`should_flip_1d_x`、`build_result_1d_model`、`build_1d_data_export_payload`、`build_1d_publication_payload`、`resolve_1d_export_key`）。
- **纯写出**：新增零 Qt 的 `bandscope/exporting/tabular_export.py`（`.mat`/`.npz`/`.csv`/`.txt` 原子写出、显式 `primary_x_key`、曲线／矩阵数据不再被当成横轴）；主窗口静态方法保留同名转发。
- **三路收拢**：选区 EDC 曲线与结果页参数冻结 `x_axis_key` 与 `source_coord_sources`/`source_coord_units`；`energy_dos` 与旧版矩形 `edc_curve` 在非完整 ROI 下改为紧凑域（不再补零）；对数页保留源曲线语义与 `x_axis_key`；画面 `_render_1d_plot` / `_render_1d_comparison_plot`、出版 `_freeze_1d` / `_freeze_1d_comparison`、数据导出 `_build_export_payload` 的全部 1D 分支（含带 `crop_regions` 的页）统一走 `Result1DModel`；`curve_renderer.render_presentation` 合成一次轴方向（不再双重反转）；`export_cropped_context` 的 1D 键名改用 `resolve_1d_export_key`，`per_curve` 比较页按 `E_i`/`intensity_i` 导出。
- **无弹窗定向导出**：新增 `bandscope/app/result_export_operations.py`（`Result1DExportRequest` / `Result1DExportOutcome` / `export_1d_result`），复用方向 C 的目标寻址与只读来源视图（`analysis_operations` 开放 `resolve_target` / `runtime_for` / `Target` / `SourceRuntimeView`）。
- **文档**：模块地图补录 `result_1d` / `tabular_export` / `result_export_operations`。

### 验收

- `tests/core/test_result_1d.py` + `tests/exporting/test_tabular_export.py`：34 项通过（含零 Qt 子进程核对）。
- `tests/integration/test_result_1d_consistency.py`：14 项通过——覆盖全部 6 类 1D 页型（含索引 E 轴、降序 E 轴、NaN 通道、ROI 作用域、温度扫描 2 点边界、动量轴插件曲线）与裁剪／裁空／裁空页，逐页比对画面、出版图（默认 `render_1d` 与 `render_presentation`，含 `x_reverse` 与翻转组合）与数据文件（`.mat`/`.npz`/`.csv`/`.txt` 回读）。
- `tests/integration/test_result_1d_export_operations.py`：6 项通过——C → D 双源后台闭环（前台焦点、活动源、页面树与目标页均不变，无弹窗）、桌面与无弹窗导出逐点一致、离线冻结快照按该页冻结的坐标来源出标签、13 个错误路径与 JSON 摘要。
- 既有断言按新契约更新：`test_edc_snapshot_export.py` 的退化 `dos-log` 路由、`test_export_payloads.py` 的上下文桩与写出签名、`test_time_integral_derivation.py` 的 `float32` 逐位断言（1D 坐标与强度统一写 `float64`）。
- 全量回归 `python -m unittest discover -s tests -t . -v`：**3507 项通过**（368 s，0 失败）。
- 定向与相邻测试（出版导出、曲线外观、导出载荷、EDC 快照导出、表格导出、E 轴翻转、EDC 集成、EDC 统一入口、裁剪模型、裁剪集成、源工作区、视图相关）全部通过。
- 真实数据验收（`.local/data/WSe2_step.npz`，E 轴为索引坐标）：选区 EDC 页的画面标签、出版图标签与模型摘要同为 `E (index)`；翻转时画面与出版图同向镜像、导出数值保持原始排列；`.npz` 保留 `index_bounds` / `kx_range` / `ky_range` / `energy_range` / `source_rotation_angle` / 作用域元数据，`.csv` 表头为 `E,intensity`。
- 人工视觉复核、150% DPI 与冻结包验收未执行。
- 一处未修的既有行为（一致性测试观察到，三路仍一致）：旋转非零时，选区内整条全 NaN 能量通道会被旋转的常数零填充当作有效样本，导出为 `0.0`（旋转 0° 时为 NaN），见 `bandscope/processing/compute_backends.py` 的 `rotate_volume(..., mode="constant", cval=0.0)` 与 `bandscope/processing/edc.py` 的 `has_valid_sample`；是否修复需产品／科学判断。
