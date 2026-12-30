# B　自定义页面、画布与交互能力

[并行探索计划](../bandscope-parallel-exploration.md)的首轮独立证据附件。基线为 `main 7bcb6527`，应用 2.2.2（`bandscope/app_metadata.py:11`），采用默认随附服务。下文的 `canvas/`、`workspace/`、`shell/`、`display_controls/` 等随附模块路径均相对 `bandscope/builtin/`，其余以仓库根为起点。标有“实测”的结果来自本轮隔离离屏运行。其余为静态追踪，推测与后续验收单列。

## 1D 案例的两个答案

**能自主缩放。** 第三方可以只提供数据模型并用宿主画布，也可以在自己的控件内处理手势。两条路径均已实测。自绘页即使完全不向宿主报告倍率，滚轮也能改变坐标轴。

**能受官方“缩放倍率比”控制，但自绘页有接入条件。** 宿主 `1d` 渲染面已接好。自绘 `custom_widget` 要让返回的页控制器实现宿主实际探测的方法。公开 `PageViewController`、`ICanvasService` 和插件开发指南没有给出这套缩放协议，按公开类型单独实现自绘页无法推导出它。外部插件经 `core.canvas` 主动调用同名缩放方法会收到 `not_authorized`。官方控件反向调用作者的控制器确实可用。

| 作者的目标 | 建页与实现 | 能复用什么 | 边界 |
| --- | --- | --- | --- |
| 仅发布一条计算结果 | 调用 `core.workspace.create_page("builtin:generic_curve", params={"base_curve": {"x_data": [...], "y_data": [...]}}, open_view=True, activate=True)` | 宿主绘图、缩放、平移、复位及符合条件的曲线工具 | 页型属随附能谱分析，需该提供者在场。数组要非空、等长。可无源。 |
| 有自己的页型，使用标准曲线外观 | 贡献 `PageTypeProvider`，选 `surface_kind="1d"`，`compute_render_model` 返回 `Curve(x,y)` 或 `DataSnapshot(kind=DataKind.CURVE_1D,...)` | 宿主创建 `BuiltinSurface2D`，画线、建立坐标映射并接好倍率与缩略图 | 伴随控件不能覆盖宿主优先选中的缩放对象。自定义页名不会自动进入内置裁剪、定标名单。 |
| 自己控制排版、绘制或多条曲线 | 选 `custom_widget`，由 `create_view_controller` 创建控件、画图和维护窗口 | 可独立使用共享控件，也可再接下节的官方面板、复位和回读 | 初次挂载不走宿主 `_render_builtin_model`。仅返回模型或仅返回 QWidget 不会自动绑定倍率。 |

依据见 `plugins/integral_demo/analysis.py:137–170`、`entry.py:467–480`（该示例默认只登记结果，见 `tests/plugins/test_official_plugins_integration.py:429–440`），`spectral_analysis/common.py:348–386`、`providers.py:128–188,297–314`，`bandscope/contracts/data.py:124–149,179–192`，`canvas/service.py:2504–2661,2695–2722,2783–2787,2895–2914`、`surfaces.py:965–1006,1433–1525`。一维快照必须给一维强度数组，首轴提供 x 值，缺轴时按索引画。

## 自绘页从建页到交互

1. 用 2.0 清单声明入口、使用的服务和贡献，激活时 `ctx.contribute(EXT_PAGE_TYPES, provider)`。定义自己的命名空间页型、来源要求、复制与导出能力，校验 `init_args["params"]`，提供序列化、反序列化、模型、控制器和导出逻辑。参考 `plugins/edc_waterfall/plugin.json`、`entry.py:751–779`、`waterfall_page.py:380–436`、`bandscope/contracts/canvas.py:430–494`。
2. 经 `ctx.get_service("core.workspace")` 建页。指定已登记的源或声明 `requires_source=False`，派生页的父页需同源。默认不打开、不抢焦点。要立即交互须核对 `ok/page_registered/view_opened/view_id`，满六格时可稍后打开或明确选择目标格；挂载由工作区负责。见 `bandscope/contracts/services.py:427–478,535–547`、`workspace/service.py:1218–1350`、`bandscope/kernel/lifecycle.py:1518–1528`。
3. 每个视图单独创建控制器，`widget()` 返回父容器下的 QWidget。以 Matplotlib 为例，用 `bandscope.ui.mpl_canvas.BandScopeFigureCanvas` 和 `bandscope.ui.curve_zoom_view.CurveZoomController(canvas, axes)`。先画曲线、确定完整自动轴限，再 `capture_baseline(new_page=True, series=((x,y),))`。控制器接收轴内滚轮和左键拖动，更新轴限与缩略图。换页重置基线，同页重绘先恢复自动范围再以 `new_page=False` 采集，保留相对位置。自绘后端也可自己维护等价状态，未验证其他后端。见 `bandscope/ui/curve_zoom_view.py:387–420,454–535,592–634`、`plugins/edc_waterfall/waterfall_page.py:103–141,235–245,288–355`。
4. 若要接官方面板，把下表的方法放在 **provider 返回的控制器** 上。宿主先找渲染面，再找该控制器，以可调用的快照方法决定选谁。没有检查 setter 和复位是否成对存在。不要从插件导入随附工具栏或操作主窗口。见 `canvas/service.py:561–628,2661,3920–3931`。

| 控制器方法 | 共用控制器的对应操作 | 缺项后果 |
| --- | --- | --- |
| `curve_zoom_snapshot()` | 返回 `zoom.snapshot()` 的映射。包含 `available, requested, aspect_ratio, effective, baseline, window`，后两项按 x0、x1、y0、y1 排列 | 缺快照或不可用时，按快照刷新会禁用工具。回显优先取 `aspect_ratio`，其次取 `requested` 的纵横比。缺 `window` 时自绘页无法从只读视口回读轴限。 |
| `set_curve_zoom_ratio(ratio_x, ratio_y)` | 若可用，调用 `zoom.set_ratio(x,y)` 并返回成功。不可用返回 False | 面板能亮但写入失败，输入可能回跳。 |
| `reset_curve_zoom()` | 若可用，调用 `zoom.reset()` 并返回成功 | 官方复位可能无效。 |
| `set_curve_zoom_listener(listener)` | 转交 `zoom.set_listener(listener)`，变化时以单个快照通知，支持传 None 解绑 | 初始读取、写后重读仍可能工作，页内手势、异步可用性变化缺少即时同步。 |

5. `on_page_updated` 负责自绘刷新，空数据时清理并显式通知可用性。按需实现焦点、主题、视图状态导出与恢复，`dispose` 断开事件和清理控件。另需测量工具时独立实现坐标、叠加层与指针钩子。见 `canvas/service.py:4136–4164`、`bandscope/contracts/canvas.py:386–427`、`docs/development/plugins.md:267–339`。官方外部瀑布图可作为倍率正例，其控制器没有提供完整测量通道。

### 官方面板到图面的实际路径

- 工作区活动页经 `shell/service.py:1031–1078,1221–1244` 转为 `WorkspaceContext.view_kind`，`custom_widget` 映射为 `custom`。`canvas/entry.py:98–124` 在 `canvas.floating_toolbar` 对 `1d/custom` 贡献倍率和复位。槽位判定与控件自身的可用性分两步，见 `shell/slots.py:986–1000`。
- 工具取贡献方 canvas 的上下文，订阅画布焦点与 `builtin.canvas.curve_zoom_changed`。提交时再取 `focused_view_id()`，把单值转成两轴请求，调用服务，再读快照。未据写入返回值提示失败。复位也重新取目标。见 `shell/service.py:530–553`、`canvas/curve_zoom_toolbar.py:130–173,202–208,274–293,450–526,575–591,633–646`。
- 冻结服务协议见 `bandscope/contracts/services.py:637–767`。运行时另放行 `viewport_snapshot(view_id)`，对自绘页以快照 `window` 补 `limits`。提供者能用自己的内部方法，普通插件受白名单约束。代理可返回一个可调用的拒绝对象，仅用 `hasattr` 或 `callable` 无法验证授权。见 `bandscope/kernel/lifecycle.py:1191–1216,1541–1567`、`registry.py:1371–1402,1511–1528`、`canvas/service.py:4280–4307`。该视口字典实际没有注释所称的最近命中和菜单目标。

### “缩放”要分别验什么

| 操作 | 状态归属和可观察结果 |
| --- | --- |
| 滚轮、平移 | 视图的 `CurveZoomState` 维护相对基线窗口，滚轮一格乘 1.25，以光标为锚，平移受全窗约束。滚轮改变共同尺度，不改请求比。 |
| 官方倍率比与复位 | 输入纵轴倍率 ÷ 横轴倍率。4 对应 (1,4)，0.5 对应 (2,1)。每轴实际倍率为请求值乘共同尺度，再限于 1 到 10⁶。复位回全窗并保留请求值，共同尺度变为最大请求值的倒数。 |
| 版式、绘制比例 | `workspace.set_view_zoomed` 控制网格单格放大。数据源 `drawing_ratio` 影响二维纵横显示与三维空间间距。瀑布图偏移量另改曲线排布。三者不能替代曲线倍率比。 |
| 数据与数值范围 | 轴限只描述可见窗口。裁剪、时间积分、数据口径和定量测量另查页参数、源与数据快照。需要“仅测可见区”时先换算绘图坐标、单位、翻转和选区，再明确传入计算范围。 |

依据为 `bandscope/core/curve_zoom.py:20–62,107–160,214–272,283–319`、`workspace/service.py:3302–3308`、`bandscope/contracts/services.py:587–595`、`canvas/service.py:692–748,2822–2829`、`plugins/edc_waterfall/waterfall_page.py:144–159`、`agent/operations.py:364–408,1110–1128`。

## 本轮实测与反例

采用仓库虚拟环境、Qt offscreen、合成数据。父进程在 `.local/outputs/` 创建独立临时目录，子进程单独设置并核对三项临时变量和 `tempfile.gettempdir()`，导入 `tests` 隔离设置，指定临时数据根、空外部根、`BANDSCOPE_SMOKE=1`。各次结束均确认临时目录已清理，根目录无新增项。

- `unittest` 加载 `tests.core.test_curve_zoom`、`tests.builtin.test_canvas_curve_zoom`、`tests.plugins.edc_waterfall.test_waterfall_curve_zoom`，**47 项通过**。已有测试分别覆盖状态机、替身内核和控制器。尤其 `tests/builtin/test_canvas_curve_zoom.py:297–329,390–462` 显式给标准面应用模型，`tests/plugins/edc_waterfall/test_waterfall_curve_zoom.py:31–85` 直接测瀑布控制器。
- 另用两次进程内探查补足整条链路。复现入口为 `tests/plugins/_official_support.py:31–43,85–106,136–147` 的 `boot_runtime` 等辅助及 `bandscope/kernel/lifecycle.py:1747–1787` 的 `activate_plugin_object`。以本地未签名身份激活内存页型插件，`requires_source=False`，通过插件代理建页。观察端在离屏外壳中取真实槽位控件，按钮打开面板、设置文本并调用 `commit_pending()`、点击复位。手势通过 Matplotlib `MouseEvent` 注入。未模拟物理鼠标、逐键录入或真实桌面。
- 输入 `x=[0,1,2,3,4]`、`y=[0,1,-1,2,0]`。自绘对照组共用相同绘制和 `CurveZoomController`，只改变控制器暴露的方法。标准页返回 `Curve`。其它插件仅从仓库载入瀑布图源码，使用 `tests/plugins/edc_waterfall/test_waterfall_page.py:29–44` 的 `valid_params()`。探查未新增仓库脚本。

| 场景 | 离屏观测 | 判读 |
| --- | --- | --- |
| 自绘，零个缩放回调 | 工具项可见，倍率与复位禁用，视口 `limits=None`。滚轮一格后实际两轴均 1.25× | 自主手势独立成立。 |
| 自绘，仅快照 | 两按钮启用。输入 4 回显 1.00，两轴仍为 1× | 存在“亮而无效”，不能靠按钮截图验收。 |
| 自绘，完整四方法 | 初始 x 为 [−0.2,4.2]，y 为 [−1.15,2.15]。中心滚一格再填 4，实际为 (1.25,5)，x 为 [0.24,3.76]，y 为 [0.17,0.83]。axes 与视口回读一致 | 复位恢复两轴基线，面板保留 4.00，实际 (1,1)。 |
| 标准自制 `1d` 与通用曲线 | 前者输入 0.5，x 变为 [0.9,3.1]，y 不变，另一自绘页仍为全窗。后者填 4，y 变为 [0.0875,0.9125] | 两条宿主画布路径均生效，无需自制面板。 |
| 外部 `edc_waterfall:waterfall` | 填 4 后 y 从 [−1.1,1.1] 变为 [−0.275,0.275]，x 不变，复位恢复 y | 真实插件也能接受官方面板控制。 |
| 普通插件经服务读写 | `curve_zoom_snapshot`、`set_curve_zoom_ratio`、`reset_curve_zoom`、`focused_view_id` 均返回 `not_authorized`。可读 `viewport_snapshot`。扩展服务 `builtin.canvas.state.export_view_limits` 对标准面返回轴限，自绘返回 None | 工具反向控制、插件主动控制、只读观测须分开说明。 |
| 数据回读 | 上述新开的标准自制、通用、自绘、瀑布图页 `capture_view_snapshot` 均为 None | `canvas/service.py:4116–4124` 仅取 `surface._snapshot`。曲线绘制没有像地图那样赋值，见 `surfaces.py:1209,1433–1482`。数值工具可能另走 `agent/runtime.py:1260–1323` 的提供者或数据服务回退。 |

三项容易混淆的行为也已复现。

1. **复位后改比值，图可能不动。** 初始填 4，复位，再填 2。回显 2.00，请求 (1,2)，实际 (1,1)，两轴全窗。共同尺度仍为 0.25。建议显示设定值和有效值，先裁决复位后修改比例是否应重新放大。
2. **局部切焦可能写错页。** 标准页 S 同时是工作区与画布焦点。通过普通插件调用 `core.canvas.set_view_focused(V, True)` 指向另一自绘页，再在官方面板填 8。工作区仍选 S，V 请求变为 (1,8)，S 仍为 (1,1)。正常切页应走 `workspace.activate_view`。见 `canvas/service.py:3941–3971`、`workspace/service.py:2639–2699`。建议由工作区统一切焦或在提交前验证两端一致，评估旧调用兼容性。
3. **数据清空与异步首帧可能留下旧按钮状态。** 同焦点下调用共享控制器 `clear()`，快照已不可用，两按钮仍亮。切出切回后禁用。重新采集基线时快照可用，两按钮仍灰，`apply(notify=True)` 后恢复。见 `bandscope/ui/curve_zoom_view.py:454–484,508–533`。建议在可用性变化时显式发快照，增加延迟首帧、失效、恢复和卸载回归。

## 其他页型与交互边界

以下为静态证据。列出的额外测试文件只作复核入口。

### B1　坐标、测量、选区和二维图

- **坐标和指针。** 1D 用绘图数据坐标，E 轴可能镜像。2D 图面按归一化图坐标绘制，再映射物理值，需处理非均匀轴和翻转。地图渲染清空曲线倍率，可另用 `drawing_aspect`、`x_viewport` 等显示信息。官方曲线按钮在 2D 隐藏，不提供同款滚轮平移与曲线复位。见 `canvas/geometry2d.py:95–155,268–348`、`surfaces.py:1190–1216,1343–1377`、`tests/builtin/test_canvas_curve_zoom.py:676–690`。悬停提示显示指针 x/y，见 `canvas/plot_coordinate_tooltip.py:326–348`，测强度仍需数据。
- **自绘测量工具。** 使用 `ext.canvas_tools`、`core.canvas.activate_tool`、`acquire_overlay_layer`。自绘页应实现双向坐标映射、`set_overlay_items` 绘制和清理、`set_pointer_sink` 转发鼠标与 Esc。坐标相对绘图控件左上，按逻辑像素。拖出轴时可补无约束映射与容差。先让活动工具命中并消费，再决定是否平移，避免拖线也拖图。见 `bandscope/contracts/canvas.py:386–415`、`canvas/service.py:3132–3161,3668–3726`、`tests/builtin/test_canvas_curve_zoom.py:331–386`。内置多曲线页可对照 `spectral_analysis/providers.py:564–729`。
- **选区有独立资格。** 2D/3D 的框选与空间裁剪依赖坐标和快照。1D 横轴裁剪按特定页型及曲线数据服务处理，通用单曲线在名单内，任意自制页和瀑布图不在 `CURVE_CROP_PAGE_KINDS`。定标另筛页型。见 `crop_selection/model.py:40–59`、`entry.py:207–219,253–266`、`manager.py:272–335,792–817`、`calibration/entry.py:442–482`、`tests/integration/test_curve_crop.py:204–229`。未声明能力时 `workspace/service.py:3839–3853` 默认把自绘页归为 1D、2D/3D 归为可选区。建议以非曲线自绘页、缺少轴的二维页验证发现结果与真实操作是否一致。

### B2　三维渲染和科研风险

| 场景 | 已见消费路径和边界 | 建议验证 |
| --- | --- | --- |
| 第三方体页 | 选 `3d`，提供 `VOLUME_3D/4D` 快照，可附伴随控件。宿主负责渲染和几何。自绘页指针桥仅 2D，不获得宿主 3D 射线或相机。插件约定不直操 VTK。见 `canvas/service.py:2525–2611,3375–3394,3687–3726`、`surfaces.py:2455–2469,2510–2529`、`plugins/AGENTS.md`。 | 对相同体数据比对内置面与独立自绘面，分别查射线、世界坐标及相机能力。 |
| 相机和外观 | 相机卡只面向 3D，写页参数 `camera_pose`，提供者须将其带入快照元数据。核心有 `reset_view_camera` 和只读视口，扩展服务 `builtin.canvas.state` 另有姿态读写与镜头读取。数据源比例还影响间距、距离和正交尺度。见 `display_controls/entry.py:161–165`、`state.py:608–648,1883–1902`、`render_support.py:226–228`、`canvas/surfaces.py:2538–2545,3118–3164`、`state_facade.py:81–119`。 | 以转交和丢弃姿态参数的两个提供者对照面板、相机回读和刷新。扩展服务方法不属于冻结核心，未实测原生相机。 |
| 3D 叠加层 | 七类声明均有校验。盒、手柄、标签有绘制和命中，粒子云有专用绘制。点和折线见命中，未找到原生绘制分支，平面未找到原生绘制或命中。见 `bandscope/contracts/canvas.py:234–296`、`canvas/overlays.py:192–248,721–825`、`surfaces.py:3326–3333,3471–3493`。 | `tests/builtin/test_canvas_overlays.py:106,363,411` 与 `canvas/test_surfaces.py:270–295,366` 不能证明桌面可见。需原生窗口逐项检查像素、命中、深度、清理，尤其防止透明命中区截获输入。 |
| 3D 工具与自定义效果 | 按下被消费可锁相机，释放或取消解锁，右键菜单先行，活动工具互斥。粒子示例为 `plugins/voxel_swarm_intro/entry.py:510,561,850–852`，能量轴不透明度示例为 `plugins/flat_band_opacity/entry.py:89–97,1001`。见 `canvas/surfaces.py:2379–2449,3529–3543`、`router.py:95–115,219–264`、`service.py:3172–3242,3283–3308`。 | 未见任意着色器注入契约。优先验证工具抢占或插件停用时相机与图层能否释放。 |

**优先复核射线数值口径。** `canvas/service.py:3396–3433` 校验 `scope` 并写入 `RayProfile3D`，调用采样时仅传射线和点数。`canvas/geometry3d.py:558–607` 使用当前几何体的数据。静态风险是请求 `source_raw` 时仍采到当前显示体，回执却标为原始。现有 `tests/builtin/test_canvas_3d_geometry.py:368–447` 不足以排除。用已知线性场与经变换且强度明显不同的同形体，固定一根射线逐口径对照解析值和帧号。若某口径无法支持，建议明确拒绝。未实测错值。

### B3　焦点、菜单、底栏与状态

- **切焦与联动。** 非活动格的首次滚轮或按下会先聚焦并吞掉事件。工作区限制同页重复开视图；复制成不同页后倍率独立，未见全局同步。面板开合按视图记忆。见 `workspace/view_grid.py:1200–1206,1254–1276`、`workspace/service.py:2340–2359,2558–2584`、`canvas/curve_zoom_toolbar.py:507–526`、`tests/builtin/test_workspace_view_grid.py:732`。联动新方向是按轴角色与单位选择只同步物理 x 区间，带上来源视图，避免相互回写；先拿反向能量轴与异单位页做拒绝测试。
- **底栏与快捷键。** 时间条可面向四类页，仍需有效源轴、页型 `interval_binding` 和可编辑状态。写回由 `binding.write` 经 `update_page_params` 驱动重算，左右键受输入焦点和滑块状态约束。到边界仍可能返回成功，需回读帧。自有命令可经 `register_command` 加快捷键和可用条件。见 `display_controls/interval_binder.py:124–182,312–353,379–439`、`shell/shortcuts.py:223–247`、`shell/service.py:656–731,1894–1940`、`docs/development/plugins.md:339–386`。
- **侧栏与菜单。** 色阶、平滑主要针对 2D/3D，相机和不透明度针对 3D，翻转、旋转写入参数后需渲染方消费。内置面接右键菜单桥。瀑布图扩展示范从二维来源菜单创建派生页，自绘控件没有同样的自动右键桥，`core.shell.build_context_menu` 限工作区提供者。见 `display_controls/entry.py:137–237`、`state.py:1959–1989,2311–2338`、`canvas/service.py:1336–1394,2669–2696`、`plugins/edc_waterfall/entry.py:765–779`、`bandscope/kernel/lifecycle.py:1161–1172`。
- **恢复。** 同页重绘、关闭重开、热重载和配方恢复是四种操作。热重载走控制器快照，配方分别保存视图导出、轴限和网格放大。内置二维面导出未含请求倍率，自绘瀑布图只存版本与视图 ID，恢复为空操作。轴限恢复直接改宿主 axes，未更新缩放状态机。推测重开后面板、缩略图和首滚可能与轴限不一致。见 `workspace/service.py:276–307,334–390`、`persistence/service.py:893–936,2006–2035,2648–2654`、`canvas/surfaces.py:1625–1634,3655–3685`、`canvas/service.py:426–461`、`plugins/edc_waterfall/waterfall_page.py:340–344`。建议双页设置不同倍率和平移，分别复查四种操作后轴限、请求值、有效倍率和首次滚轮。

## 交叉复核与建议

[A 的 P1 和业务清单](A.md)与本组结果一致。画布可读视口，页面数值、渲染快照和坐标范围要分别验收。`builtin.data.set_drawing_ratio` 改源绘制比例，`builtin.spectral_analysis.curve_pages` 提供曲线轴业务，两者都不能充当自绘页的倍率回调。[D 的作者路线第 3 节](D.md)同样区分宿主绘制、自绘手势和接入面板。[总指挥抽查第 4 节](checks.md)用替身内核和记录型控制器独立复现了只读快照让两按钮启用、填 4 或 0.5 仍回显 1.00 的反例。本组在真实内核和绘图控件上验证了填 4 后轴限不变，也验证了完整接入时轴限确实改变。按 D 的提示，离屏验收必须触发提交并查目标页，单用 `set_control_value` 对输入框只调用 `setText`（`bandscope/kernel/selftest_runner.py:631–634`、`canvas/curve_zoom_toolbar.py:233–234`）。

1. 先由画布与工作区核对跨页误写和射线口径，前者有离屏复现，后者仍需数值反例。分开处理，防止用 UI 可见性判断科研正确性。
2. 由画布与契约负责人评估把已有四方法整理为可选协议，给出单曲线自绘最小样例，分别判断读、写、复位、通知能力，并补外部插件经实际槽位的回归。优先保留旧控制器兼容性。是否允许插件主动控制其他页，是独立的授权决策。
3. 后续做原生桌面与 VTK 视觉验收、配方和热重载专项验证。本轮未执行这些项目，也未跑发行包验证或全量回归。交叉复核限于上述本地证据附件，未新增产品实现。
