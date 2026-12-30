# A　外部插件可复用的随附业务能力

首轮证据附件，供 B、C、D 复查。基线为 `main 7bcb6527b87a6a93fa4d3a0dddc8796783dfddf9`，源码 2.2.2，插件 API 2.0，公共契约 2.0-rc1。版本依据为 `bandscope/app_metadata.py:11`、`bandscope/builtin/product_manifest.json:1–54` 与 `bandscope/contracts/plugin.py:19–29`。范围见[并行探索计划](../bandscope-parallel-exploration.md)。本文只记录证据与方案，状态由总指挥维护。

**结论**　插件可以让宿主管理数据、计算、视图和结果页，调用现成切片与能谱命令，订阅变化，向现有流程加入算法。作者最容易重复实现的是三件事：取得语义正确的派生页数值，围绕指定页和修订号安全组合多个操作，以及把外部分析或定标贡献送入内置的校验、确认、建页和重算流程。前两项有现成入口但存在实测反例，第三项已有内部实现，适合补公共调用入口。

## 先复查这三条

| 复查方 | 场景与实测 | 对作者的影响 |
|---|---|---|
| C、B | 同一张加权路径切片，`core.data.capture_view_data` 的 `page_raw` 和 `displayed_current` 均返回 6×6×8、均值 3，`core.canvas.capture_view_snapshot` 返回 8×5、均值 6。见 P1 | 要分析渲染结果，须核对页、视图、维度和轴。未挂载页不能保证有画布快照。 |
| C、D | 通过框选命令改坐标后，公开选区服务仍接受旧修订。传有效选区 ID 创建增强区域抛异常，给非活动页加全局锁时锁到了活动页。见 P2 | 即使回执成功也需读回目标，不能只凭 `committed` 事件保护并发写入。 |
| D、B | 13 个随附插件在无数据时列出 52 个命令，全部显示可用，参数模式全部为空。一个过期的来源页 ID 实际在活动页下生成了切片。见 P3 | 目录可以找命令，参数、适用性、来源与结果仍需逐项确认。自制页声明能力也需核对工具消费方。 |

### 判据与复查方法

- **已开放**指有公共契约或明确的作者文档，且能追到默认提供者的消费路径。**部分开放**指有可用子集、实现放行但缺稳定签名，或部分分支不满足语义。**仅内部可用**限定到列出的完整操作，未查到通过公开接口委托该操作的生产入口。**未核实**用于证据不足或未执行的条件。只经 `PluginContext` 调用，不把私导实现、主窗口或直接拿到内核运行时算入。
- 下文无实测标记的内容来自静态源码和测试断言。文件均相对仓库根，`B/` 表示 `bandscope/builtin/`，`K/` 表示 `bandscope/kernel/`，`C/` 表示 `bandscope/contracts/`，`T/` 表示 `tests/integration/`。表中 `entry.py` 默认在该行的随附插件目录。前缀为 `builtin.` 的业务服务由对应插件提供，插件或可选服务缺失时先用 `ctx.get_service(id, required=False)`。必需的 7 项核心服务与可选的更新、Agent 见 `C/services.py:51–78`。
- **P1–P4 为两次离屏合成探测**。使用仓库虚拟环境、`tests` 隔离、独立临时数据根、无外部加载的 `KernelRuntime`，按 `T/test_stage4a_extensibility.py:189–208` 注册内核服务，依次激活 shell、data、canvas、workspace、display_controls、crop_selection、local_enhancement、denoise、slicing、spectral_analysis、calibration、persistence、export，再激活普通 `lab_observer`。观察者只用自己的 `ctx` 和公开贡献对象。未加载 Agent、更新及四个独立官方包。用 `T/test_stage4b_extensibility.py:112–122` 的合成 NPZ，两个独立文件填充值均为 3，经 `builtin.data.load_source(auto_open=False)` 加载并建 `builtin:home`，A 开视图并激活，B 不开视图且不激活。两次均核对临时路径、关闭内核、清理本次目录，根目录无新增项。没有运行整套测试、真实桌面、安装包、联网更新、模型或 MCP。

## 可复现的调用差异

### P1　页面数值和视图数值

**实测**　复用 `T/test_stage4c_extensibility.py:41–75` 的 `lab_slice:weighted`，在 A 下用 `workspace.create_page("builtin:path_slice", …)`，传节点 (−0.5, −1)、(0.5, 1)、`sampler_id`、`sampler_params={"weight": 2.0}`、厚度 0.2，开视图且不激活。采样回调收到一次请求。对同一页分别按页取 `page_raw`、按视图取 `displayed_current`，并取画布快照，结果见首表。另一张内置 XY 积分页的 `page_raw` 为 6×6×8、均值 3，画布为 6×6、均值 12。

**解释与边界**　`B/data/service.py:1821–1855,2164–2228` 按登记源和显示状态构建帧、切面、裁剪等数据。路径采样在 `B/slicing/path_pages.py:625–645,1059–1074`，`B/canvas/service.py:4116–4124` 读取已挂载渲染面的快照，否则可能返回空。不能据此推断所有自定义页、所有导出器都取错数据。向 `builtin.slicing:generate_path_slice` 传同一采样器和参数，命令成功却未新增该回调，结果页无该 ID。包装器只转发节点、厚度、导引、标签与标题（`B/slicing/entry.py:493–506`）。应对照开视图、关视图、改参、重算和显式导出后的数组、轴及来源。

### P2　选区、局部增强与状态归属

| 实测操作 | 结果与源码原因 | 反例边界及复查 |
|---|---|---|
| 在 A 用 `commit_selection_update(op="add")` 加框 [−0.5, 0.5, −1, 1, −2, −1]，读取 `active_id=1`、掩膜计数 8。再调用 `create_region_from_selection(A, selection_id=1)` | 抛 `AttributeError: _extract_bounds_from_entry`。增强服务经代理读取其他服务的下划线方法，见 `B/local_enhancement/service.py:240–260`、`K/registry.py:1511–1518` | 省略 ID 复制活动框成功。既有 `T/test_stage4b_extensibility.py:236–259` 测活动框和直接边界。补测非活动框、无此 ID、换焦后再提交。 |
| 用区域 ID 批量更新字典型 `bounds` | `invalid_params`，调用传 3 个位置参数，函数只接 2 个，见 `B/local_enhancement/service.py:174–191`、`bandscope/core/local_enhancement.py:123` | 创建时回执的 `bounds` 与 `physical_bounds` 数值一致。窗口另有逻辑坐标换算（`controller.py:304–350`，同插件）。非等距、下降轴上最终覆盖体素是否一致**未核实**。 |
| 订阅 `builtin.crop_selection.committed`，记录初次提交后修订 3。用 `builtin.crop_selection:update_selection` 改为 [−0.9, −0.2, −1.8, −0.5, −2.8, −2]，再用旧修订 3 提交原框 | 命令内外成功，读回边界已改，修订仍为 3，事件数仍为 1。旧修订写入成功后事件数变为 2。`B/crop_selection/entry.py:301–318` 直连 manager，`service.py:75–90,283–341` 另计修订和发事件，`bandscope/core/page_selections.py:55–57,189–209` 保留创建序号 | 全部经服务提交时已有拒绝旧修订的断言（`T/test_stage4b_extensibility.py:202–225`）。须把命令、拖拽、批量、恢复、定标纳入相同对照。 |
| 两页都有区域，A 活动，两页初始均未锁。调 `set_region_lock(B, locked=True)`，不指定区域 | 回执成功并指向 B，读回 A 已锁、B 未锁。`B/local_enhancement/service.py:95–102` 未向 `controller.py:1096–1107` 传目标页 | 单区域分支按页查找（`service.py:104–127`）。验收应比对目标页、非目标页、回执与事件四者。 |

### P3　发现命令、选择目标、核对结果

**实测**　无数据时 `shell.list_commands(available_only=True)` 与全表均为 52 项，52 项 `params_schema` 都为空。给 `builtin.slicing:create_axis_slice` 传非法轴得到外层 `ok=True`，内层 `ok=False, code=invalid_params`。两源场景传不存在的 `source_page_id="missing-X"` 与合法轴 XY，内外均成功，新页父级为 A。原因是 `B/slicing/entry.py:476–491` 未区分找不到和省略，`B/slicing/runtime.py:925–940` 回退活动页。此例不能推及所有命令。建议显式 ID 失效时返回错误且不建页，省略 ID 才取焦点。

**同名动作也有差异**　从 `ctx.contributions("agent.tools")` 取 `builtin.spectral_analysis:set_second_derivative_threshold` 的贡献，以 A 和阈值 1 直接调用其处理函数，实测 `TypeError`，重复传入 `page_id`。同 ID 外壳命令正常返回“只有二阶导结果页支持修改阈值”的业务拒绝。对照 `B/spectral_analysis/entry.py:408–416,538–541,658–662`、`runtime.py:1391–1407`、`tests/builtin/test_spectral_analysis_plugin.py:1047–1058`。这是贡献处理函数的局部对照，未经过 Agent 授权、调度或模型。建议补合法二阶导页的两种入口一致性检查。

### P4　文件筛选与实际读取

**实测**　激活 `T/test_stage4a_extensibility.py:38–98,178–187` 的读取器，`core.data.file_dialog_filters()` 含 `*.labjson`。同一合成文件经 `builtin.data.load_source` 外层成功，内层 `input_unavailable`，提示不支持该类型。经 `core.data.load_datasets` 选 A、损坏组、B 得 `ok=False, partial=True` 且有两个成功源 ID。遇到部分成功要保留逐组结果。

**静态追踪**　`B/data/widgets.py:85–90,128`、`ui_controller.py:877–886,1056–1075` 接入动态筛选，默认准备路径和加载命令仍通向 NPZ/MAT 分支（`service.py:128–142,477–503`、`entry.py:309–336`）。扩展读取走 `service.py:605–675`、`readers.py:358–368,413–443,478–497`。既有测试第 221–231 行直接调多集接口。文件对话框、拖放和配方重开各入口的真实桌面结果未核实。

## A1　随附业务清单

提供者列省略 `builtin.`。入口均由外部插件经服务代理、外壳命令或扩展点使用。命令按完整 ID 调 `core.shell.execute_command`，表中同一前缀的后续命令省略前缀。表内列出消费方或对应调用证据。业务方法标为部分开放时，作者要自行处理所列缺口。

| 提供者与业务 | 开放程度、公开入口与条件 | 注册、消费方和局限 |
|---|---|---|
| shell　界面、设置、主题、快捷键、插件管理 | **已开放** `core.shell` 的槽位、锚点、命令、提示、主题、设置。**部分开放** 命令元数据。**仅内部可用** 主窗口管理、安装事务与切换核心提供者 | `entry.py:65`，`B/shell/service.py:486–513,581–654,1502–1544,1675–1687,1718,1767`。工作区贡献两个结构区（`B/workspace/entry.py:65–75`），项目审查命令另验 Agent 身份。切换提供者须显式确认，见[插件开发](../../development/plugins.md)第 132 行。 |
| workspace　多源、页树、空视图、焦点、复制与派生页 | **已开放** `core.workspace.list_sources/switch_source/create_page/update_page_params/duplicate_page` 及视图管理，最多 6 视图。**部分开放** `describe_page_semantics`。页型须有有效贡献和上下文 | `entry.py:65`，`C/services.py:337,427–554`，`B/workspace/service.py:1218–1304,1681,2558,3777–3875`。页型作者负责初始化与能力说明，宿主管页和视图。自定义控件缺声明时有推断，不能据此保证选区、导出和曲线联动。 |
| data　数据、轴、处理与计算 | **已开放** `core.data.capture_view_data/list_axes/drawing_ratio/default_drawing_ratio/register_derived_volume`，`core.compute.submit_task/active_backend/is_cuda_available`。**部分开放** 多集读取、重开和 `builtin.data.load_source`、`open_axis_dialog`、`apply_calibration`、`set_drawing_ratio`、`unload_source` | `entry.py:142–153,309–415`，`C/services.py:557–634`，`B/data/compute_service.py:579–640`。定标在 `B/calibration/runtime.py:547` 调应用命令，配方在 `B/persistence/service.py:1732` 调卸载命令。后台任务须传 owner、代次，返回任务句柄。没有公共的任意 GPU 内核调度或按 ID 找回别家任务的方法。见 P1、P4。 |
| canvas　渲染、拾取、工具、叠加层、相机 | **已开放** `core.canvas` 坐标互转、射线与取样、图层、工具激活、刷新、重置相机、切片定位、快照。**部分开放** `viewport_snapshot`、`builtin.canvas.state` 视图范围、相机、轴标题 | `entry.py:67–74`，`C/services.py:637–766`，`B/canvas/service.py:1654–1671,2525–2542,3556–3584,4116–4124,4280`，`state_facade.py:57–118`。挂载归工作区，图层按调用方归属。出版导出使用状态服务（`B/export/publication_state.py:26–27`）。 |
| display_controls　色带、色阶、不透明度、相机、旋转和时间区间 | **已开放** `ext.colormaps` 增加 LUT，自定义页可实现文档的 `interval_binding`。**部分开放** `builtin.display_controls.state` 的样式、颜色、相机、旋转操作，需区分页与视图 | `entry.py:433`，`B/display_controls/colormaps.py:35–51`、`state.py:1452–1568,1874–1904,2162–2166,2297–2311,2379–2438`。显示与导出可消费。色带停用后的冻结样本见 `T/test_stage4b_extensibility.py:158–183`。控件布局、直方图调度不在核心契约。 |
| denoise　分维度去噪、祖先同步与缓存 | **已开放** `ext.denoise_methods` 加步骤，`ext.source_transforms` 供源变换。**部分开放** `builtin.denoise.pipeline` 的 `list_methods/set_pipeline/apply_async/sync_ancestors`，没有独立冻结 Protocol | `entry.py:333`，`B/denoise/catalog.py:503–528,606–631`，`pipeline.py:932,1391,1492–1516,1695–1713,1866,2313–2345`。数据服务抓取已提交源变换，1D/2D 渲染处理另走页路径。直接调算法不会自动写管线和缓存。 |
| crop_selection　裁剪、置空、框选、草稿 | **已开放** `builtin.crop_selection.service` 读取快照、掩膜、预览、提交和重映射。**部分开放** `builtin.crop_selection:apply_crop`、`apply_erase`、`list_selections`、增删改、草稿提交等 13 个命令 | `entry.py:43–55,236,301–318`、`B/crop_selection/service.py:202–238,240–372`。能谱通过命令取框（`B/spectral_analysis/runtime.py:547–568`），增强通过服务取框。曲线裁剪有内置页型集合（`B/crop_selection/model.py:44–55`、`manager.py:275–285`）。见 P2。 |
| local_enhancement　区域、锁定、批量样式 | **部分开放** `builtin.local_enhancement.service.get_regions_snapshot/create_region_from_selection/set_region_lock/batch_update_regions`。活动框可复制为独立区域，局部锁可跳过 | `entry.py:191`，`B/local_enhancement/service.py:55–127,129–208,226–303`。消费框选，样式同步由 `B/display_controls/state.py:95–96,900` 接收。调用方需逐项查错误、跳过项并读回两页。见 P2。 |
| slicing　轴积分、三向切片、路径切片 | **部分开放** `builtin.slicing:create_axis_slice`、`slice_three_directions` 取 3D 页，`generate_path_slice` 取 XY 二维图，`toggle_path_selection` 切工具。**已开放** `ext.path_samplers`，可借建页参数指定 | `entry.py:468–557`，`B/slicing/runtime.py:925–971,1049–1102`，`samplers.py:172–187,269–280`。无专门的切片服务。路径页确实调用第三方算法，生成命令不转发采样器。见 P1、P3。 |
| spectral_analysis　EDC、积分、DOS、二阶导、比较曲线 | **部分开放** `builtin.spectral_analysis:create_edc` 依赖选区，`create_slice_dos` 要求多帧，另有 `create_energy_dos/create_second_derivative/set_second_derivative_threshold/log_curve/copy_curve/paste_curve`。轴读写服务 `builtin.spectral_analysis.curve_pages` 为 1.0 | `entry.py:590–613,644–683`，`B/spectral_analysis/runtime.py:1049–1067,1153–1173`，`curve_pages.py:57–69,828,878`。定标消费曲线轴（`B/calibration/slice_geometry.py:598`）。**仅内部可用** 现成外部分析发现、执行和原页重算组合，见下文。 |
| calibration　动量、能量、悬浮工具、完整源导出 | **部分开放** `builtin.calibration:open_momentum_dialog/open_energy_dialog/export_source`，数据侧另有坐标提交命令。**仅内部可用** 外部候选的整套验证与确认提交 | `entry.py:342,373–410`，`B/calibration/runtime.py:547,1286–1312`、`solvers.py:114,180`。对话框需要 UI。仅调用数据写入不能获得求解、确认、事件与重映射的完整语义。 |
| persistence　配方、页状态、缺插件降级 | **已开放** `core.persistence.save_recipe/load_recipe/capture_page_state/restore_page_state/build_view_recipe`。提供者负责序列化，宿主维护 Schema 8、来源与占位 | `entry.py:377,517`，`B/persistence/service.py:218–255,485–506,554–577,1301,2517`。菜单经命令调用（`entry.py:190,243`）。缺页型保留包络，运行时占位断言见 `tests/builtin/test_persistence.py:623–679`。带父链完整文件逐字节相等未核实。 |
| export　表格、出版图、定标体、Blender 与外部格式 | **已开放** `core.export.list_formats/export_page`、`ext.exporters`。**部分开放** `describe_formats/pre_export_summary` 和 `scope/allow_skip_missing`。自有页载荷与通用格式有不同分支 | `entry.py:48–51,70,199–254`，`B/export/service.py:119–141,257,299–321,379,719–799,835–847`。UI 经 `B/export/ui.py:190` 调命令。指定范围时应核对实际写入内容与页提供者导出的差异，见 P1。 |
| updates　版本、更新源与官方插件目录 | **已开放** 可选 `core.updates.current_source/available_sources/check_for_update/fetch_official_catalog`。**仅内部可用** 目录包下载与管理安装链 | `entry.py:50`，`B/updates/service.py:569,1035,1272–1284`。即使 `C/services.py:864–878` 声明下载，默认实现仍拒绝普通插件。外壳管理页消费目录（`B/shell/plugin_manager.py:527,657`）。 |
| agent　工具、契约查询、交互自测、对话 | **已开放** 可选 `core.agent.list_tools/inspect_plugin_contracts/test_plugin_interaction/authorization_level` 与 `agent.tools`。**部分开放** `builtin.agent:open_panel`。会话、制作、授权调度没有通用执行服务 | `entry.py:35,250,301–325`、`B/agent/service.py:20–33`、`runtime.py:1387–1406,1777–1786`。贡献可能提供函数或命令 ID，列举或直调函数不包含完整授权、请求去重与结果处理。见 P3。 |

## A2　从作者侧核对契约、注册与调用

### 服务、命令与事件

1. **取得服务**　`ctx.get_service` 默认缺失抛 `KeyError`，可选查询返回 `None`。只读 `kernel.extension_catalog.list_services()` 枚举非内核实现的公有可调用成员，未按调用方权限过滤（`K/lifecycle.py:224–246,1289–1336,1461–1469`）。实测目录中 `core.data` 有 52 个方法，普通插件 `data.list_sources()` 得 `not_authorized`，`workspace.list_sources()` 正常。存在同名属性或可调用包装不能证明获权（`K/registry.py:1343–1358,1511–1529`）。
2. **核对代理**　`K/lifecycle.py:1139–1216,1518–1568,1640–1679` 和 `tests/kernel/test_authority_rules.py:431–529` 给出分界。工作区提供者负责 `data.list_sources/unload_source`、`canvas.attach_view/detach_view`、`shell.refresh_slots/build_context_menu`，外壳提供者负责 `canvas.subscribe_refresh_status`、`workspace.reorder_page`。普通插件仅能为自己设置体事件采样限额。与此相对，内核另放行下表 13 个 Protocol 外方法，替代提供者能否支持须另查。业务扩展服务未统一采用核心方法白名单（`K/registry.py:100–115`），其中只有选区、增强在[开发文档](../../development/plugins.md)第 164–167 行明确列为公开业务服务。其余四项是可查到的跨插件实现，不能把诸如 `close` 的管理方法当作者接口。

| Protocol 外但默认放行 | 实现位置 |
|---|---|
| `core.shell.list_commands/describe_command/is_command_available` | `B/shell/service.py:620–654`，对照 `C/ui.py:265–319` |
| `core.workspace.describe_page_semantics`、`core.canvas.viewport_snapshot` | `B/workspace/service.py:3777`、`B/canvas/service.py:4280` |
| `core.data.file_dialog_filters/probe_file/list_datasets/load_datasets/source_provenance/reopen_source_from_provenance` | `B/data/service.py:605–729`，对照 `C/services.py:557–605` |
| `core.export.describe_formats/pre_export_summary` | `B/export/service.py:257,379`，对照 `C/services.py:806–822` |

3. **注册与执行命令**　`ctx.track(shell.register_command(...))` 明确跟踪外壳返回的句柄。重复 ID 被拒，`available` 只检查注册和 `when`，执行时检查 `CommandReceipt.ok/code`，再按实际类型核对 `result` 内的对象、字典或逐项回执（`C/ui.py:256–298`、`B/shell/service.py:581–654,708–731`）。命令清理示例见 `T/test_stage4a_extensibility.py:104–114,278–284`。不要把普通命令当作 Agent 的带请求 ID 操作（开发文档第 413–418 行）。
4. **订阅和发布**　`C/services.py:300–334` 列主题。外部插件可订阅工作区源、页、视图、焦点，数据装卸，画布体事件与工具，主题及内核生命周期。开发文档第 205 行遗漏 `canvas.tool_changed`、`kernel.extensions_changed`、暂停和恢复。画布工具实发见 `B/canvas/service.py:3581–3584`。选区预览、提交和增强区域变化另见 P2 与 `B/local_enhancement/service.py:13,98–101`。发自有事件用 `<plugin_id>.*`，内核保留、服务命名空间限当前提供者。总线同步通知并隔离异常，订阅者应只读载荷并重查状态（`K/lifecycle.py:270–304`、`K/registry.py:1208–1219`）。

### 16 个扩展点的消费证据

[作者指南](../../../插件开发指南.md)第 168–202 行列出了两种注册方式。经典 10 项用顶层 `contributes` 与 `ctx.contribute`。外壳收 `ui.slot`、`ext.shell_regions`、`ext.settings_pages`（`B/shell/service.py:486–513`），工作区与画布消费 `ext.page_types`（建页与挂载见 A1），画布收 `ext.canvas_tools`、`ext.volume_display_hooks`（`B/canvas/service.py:3168,3465`），自测宿主收 `ext.canvas_test_surfaces`（`K/selftest_runner.py:451–453`），数据收 `ext.source_transforms`（`B/data/service.py:1871–1908`），导出收 `ext.exporters`，Agent 收 `agent.tools`（实现见 A1）。本轮即使未启用 Agent，后者仍有 47 项贡献。贡献数不表示可完成的任务数。

托管 6 项从 2.0.6 起用 `extensions.contributes` 与 `ctx.extensions.register`，定义者和贡献须可用且版本匹配。可 `list(point, available_only=False)` 查原因，再 `resolve(point,id).invoke(request)`。旧 `ctx.contributions` 对已定义托管点返回空，实测去噪旧入口为 0。见 `C/plugin.py:299–383`、`C/services.py:112–127,293–296`、`K/lifecycle.py:248–268`。下表数量是 P3 同一环境在加入合成贡献前的可用条目。

| 托管点 | 数量 | 业务消费与证据边界 |
|---|---:|---|
| `ext.denoise_methods` | 21 | 3D/逐帧、跨帧、2D、1D 分别 6、5、6、4 个 ID。开发文档第 157 行的“6 种”不能当全量 ID 数。内置引擎和外部句柄走不同分支，见 A1。维度写顶层 `applicable_dims`，对照 `C/plugin.py:353–367`、`B/denoise/catalog.py:684` 与 `B/agent/contracts_introspection.py:553` 的 metadata 示例。 |
| `ext.data_readers` | 2 | NPZ、MAT 有内置分支，外部处理器经多集读取消费。P4 说明筛选器和加载器的差异。 |
| `ext.colormaps` | 0 | 此数仅表示托管贡献，不包含常规内置色带。显示目录刷新外部 LUT，已有停用回退断言，见 A1。 |
| `ext.path_samplers` | 1 | `builtin.slicing:linear` 已注册，内置线性路径另有直调。外部采样器确实可通过页参数执行，见 P1。 |
| `ext.spectral_analyses` | 0 | 加入合成贡献后可见 `lab_spec:mean_edc`。内部 `B/spectral_analysis/analyses.py:84,145,328` 完成兼容性、建页、重算。 |
| `ext.calibration_solvers` | 0 | 加入合成贡献后可见 `lab_calib:shift`。内部 `B/calibration/solvers.py:74,114,180` 发现、求解、提交。 |

**开放贡献与复用宿主编排的分界**　后两项的 `T/test_stage4c_extensibility.py:269–335` 直接调 `spec_p.runtime`、`calib_p.runtime`。在 `bandscope/` 与 `plugins/` 按 `run_external_analysis`、`recompute_external_analysis`、`solve_with_solver`、`commit_solver_candidate` 和目录调用检索，追到 `B/spectral_analysis/runtime.py:2063–2116`、`B/calibration/runtime.py:1286–1312` 的包装，但未找到生产菜单或公共命令委托这套流程。实测合成贡献可列出，命令仍为 8 个能谱和 3 个定标动作。外部作者能自己调用匹配处理器、登记页或写坐标，需自行补齐输入组装、校验、确认和重算。请求类型 `DenoiseStepRequest`、`PathSliceRequest`、`SpectralAnalysisRequest` 还分别在 `B/denoise/catalog.py:313`、`B/slicing/samplers.py:28`、`B/spectral_analysis/analyses.py:22`。仅有结构示例，不能要求外部作者私导。

## A3　跨插件组合与缺失处理

### 四个独立官方包

均为**部分开放**。四份 `plugins/<id>/plugin.json` 未声明业务服务，安装且激活、外壳命令注册成功时可用。普通插件可调下列命令，参数参照各自 `entry.py`。停用后重新发现，避免持有贡献实例。下表为静态证据。

| 插件和命令，均以 `<id>:` 为前缀 | 使用条件、状态归属、组合边界 | `plugins/<id>/entry.py` |
|---|---|---|
| `flat_band_opacity` 的 `set_state/clear` | 体显示钩子和卡片。`set_state` 能指页，`clear` 清活动页条目、保留启用态。读回页参数，不能把显示倍率作为改写强度。 | 49–51、625–692、1045–1063 |
| `integral_demo` 的 `analyze/cancel` | 取活动二维页，先画布后数据。提交后台积分返回 task_id，完成后核对代次并登记 `builtin:generic_curve`，不激活。取消针对该实例当前任务。依赖通用曲线提供者，需另查结果页。 | 49–51、267–323、344–396、458–517、620–638 |
| `edc_waterfall` 的 `create` | 取当前适用轴积分或裁剪页，轴索引 0 或 1，排除擦除。忽略定向参数，回执含 page_id 和 view_opened。无法直接接上积分演示产生的 1D 页。 | 57、113–131、628–696、817–829 |
| `voxel_swarm_intro` 的 `set_params/clear_overlays` | 参数属插件，动画依赖体加载、过渡或迁移事件。清理覆盖运行中的叠加层，不提供按数据源运行的计算服务。 | 64–65、367–400、767–785、828–900 |

现有宿主流程证据见 `T/test_parity_flow_7_plugin_lifecycle.py:256–265,352–415,541–587`，其中部分成功路径使用插件运行时。瀑布图占位往返测试 `tests/plugins/test_official_plugins_integration.py:324–377` 修改了父链条件。建议用真实父页关系、无焦点和中途停用分别验收。另对照瀑布页省略范围与显式 `page_raw` 的 NPZ 键、形状、单位。静态上后者可进入通用抓取，实际文件差异**未核实**（`B/export/service.py:299–321,754–799`、`plugins/edc_waterfall/waterfall_page.py:380–409,424–449`）。

### 第三方互相扩展

| 需要 | 现有做法与生命周期 | 依据和最小复查 |
|---|---|---|
| 同事为面板加算法 | 面板定义 `lab_fit:models`，算法包注册 `lab_lines:lorentz`。双方声明版本，面板订阅变化并重列。缺定义方时可选贡献不可用。句柄绑定定义者和贡献者实例，任一方重载后重新解析 | [作者指南](../../../插件开发指南.md)第 239–330 行，`K/registry.py:707–751,800–827,855–949`，`tests/kernel/test_extension_catalog_lifecycle.py:75–129`。双向加载，分别停用，检查旧句柄拒绝与新句柄结果。 |
| 单个服务、命令或共享通知 | 服务代理绑定调用者，每次调用按 ID 重找提供者，提供者消失可抛错，替换后可转到新实例。调用者封口则旧代理失效。经典贡献返回对象，不具备同样的双向失效保证。插件设置、数据目录与短期视图状态分开保存 | `K/lifecycle.py:224–268,305–320,1763–1769`、`K/registry.py:1251–1263,1293–1369`、`C/plugin.py:465–514,534–546`。检查重载前保存的代理、贡献和视图 ID 各自行为。 |
| 停用被依赖的包 | 管理器预览影响，确认后先暂停硬依赖方并保留启用意愿，条件满足后尝试恢复。可选依赖应降级。直接停用、热替换、结束试用有各自路径，不能互相替代验收 | `K/plugin_manager.py:488–639,1370–1389,1477–1525,1569–1637`、`K/lifecycle.py:2146–2186,2252–2268`、`K/trial.py:388–415`。现有 `tests/kernel/test_extension_catalog_lifecycle.py:290–344` 重读登记表，仍需完整启动验证。 |
| 计算中更换算法包 | `submit_task` 有主 owner、代次、取消和完成回调。去噪另以内部 `__involved_plugins__` 登记参与者，公共签名没有正式的多提供者字段。外部流程需自管结果与来源关联 | `C/services.py:609–634`、`B/data/compute_service.py:350–357,594–640,1063–1125`、`B/denoise/pipeline.py:2114–2135`。模拟调用方仍活跃而算法包先停用，核对任务排空和迟到结果。 |

**未核实的启动风险**　安装检查收集在场清单和已激活的扩展点，双工程试用合并活跃清单。冷启动第二阶段只把外部清单与已激活服务 ID 交给规划器。规划器在本批清单查插件、扩展点与服务版本。因此硬依赖 `builtin.denoise` 或 `ext.denoise_methods` 的外部包可能在安装时通过，重启时被报缺依赖。仅通过额外 ID 满足的服务可能漏验版本。此推断不适用于仅贡献算法或可选依赖。见 `K/plugin_manager.py:358–422`、`K/trial.py:447–470`、`K/lifecycle.py:610–697,2826–2835,3012–3051`。另有试用失败路径引用 `DEPENDENCY_MISSING`，枚举为 `MISSING_DEPENDENCY`（`C/errors.py:23`）。最小验证用三份必需依赖清单和一份可选对照，依次比较安装、双工程试用、完整冷启动、提供者抛错、降级及恢复的实际实例和错误码。

## 建议顺序与复核分工

1. **先保护数值与写入目标（C、B）**。补页型提供者按页、范围、代次返回数值的接口，附来源、轴、实际变换和不可用原因。显示快照保留独立口径。框选各写入口共享修订和提交事件，区域操作传递目标页，失效目标拒绝写入。以 P1–P3 和跨页切焦为验收条件。源数据原始读取须明确传 `scope="source_raw", include_source_transforms=False`，默认会尝试应用变换，失败可能跳过（`B/data/service.py:1844–1849,1871–1908`）。
2. **把现有能力说明清楚（D、B）**。先补齐代理已放行的 13 个方法、命令参数、返回类型、授权和焦点规则，服务目录区分实现存在与当前可调用。将测试中的 `kernel.services.lookup` 换成普通观察者视角另作对照。B 可分别检查 `set_view_zoomed` 的布局行为、源绘制比例、`B/canvas/surfaces.py:798,1484–1491` 的曲线基线和自定义控制器。现有指针与叠加层钩子（开发文档第 305–338 行）本身不能证明倍率联动。
3. **复用已有编排（C、D）**。先让默认打开、选择数据集和配方重开共用读取器分派。再提供能谱的发现、运行、重算以及定标的求解、预览、确认服务，发布请求与回执类型。开放定标前先验证双源切焦、单轴与全轴平移。候选代次读取未指定目标，数据提交和求解器均有重映射路径（`B/calibration/solvers.py:100–112,201–215,240–252,276–310`、`B/data/service.py:1069–1093,1137,1172–1179`）。错代次或二次映射是静态风险，要求旧候选被拒、选区只移动一次。
4. **跨插件长任务与恢复（内核、D）**。先验证上述启动差异，再决定是否统一依赖解析。为后台任务补参与插件、来源代次、结果页 ID 与完成状态查询。保留宿主确认、主窗口管理和安装权限边界。以上均为候选设计，未实施。
