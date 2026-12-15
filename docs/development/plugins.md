# 插件开发

## 接口与目录

插件源码放 `plugins/<id>/`，包含 `plugin.json`、`README.md`、入口模块和功能资源；测试放 `tests/plugins/<id>/`。现有平带插件（渲染效果，API 1）、二维积分演示插件（分析任务，API 2）、EDC 瀑布图插件（派生结果与集成动作，API 3）与体素蜂群入场插件（体数据叠加层，API 5）分别作为各类示例；API 6 动作与数值任务的离线参考和范例随应用分发（`bandscope.extensions.api_reference`，可由制作工具 `query_plugin_api` 查询）。

```python
from bandscope.extensions.api import (
    Plugin, PluginContext, PluginHost,        # API 1：上下文、刷新、提示
    PluginHostV2, AnalysisInput2D, AnalysisCurve1D,  # API 2：分析任务
    PluginHostV3, DerivedInput2D, DerivedWaterfallResult, IntegrationAction,  # API 3：派生结果
    PluginHostV5, VolumeIntroSource, VolumeIntroPoints,  # API 5：体数据入场叠加层
    PluginHostV6, PluginAction, ActionParameter,  # API 6：可调用动作与数值任务
    PluginHostV7,  # API 7：宿主三向切片
    NumericInput, NumericBlock, NumericTaskHandle,  # API 6：只读输入、分块与任务句柄
    NumericCurvesResult, NumericMap2D, NumericVolumeResult,  # API 6：数值结果
)
from bandscope.extensions.ui import theme, ActionButton, SyncedSlider, SyncedSwitch
```

`api` 不导入 Qt / VTK，可独立测试；`ui` 在界面初始化后使用。宿主安装管理、面板生命周期及主窗口接入属于内部实现。

插件不得直接访问主窗口私有字段、直接操作 VTK 或修改原始强度。渲染、色条、结果页与导出数值都由宿主按自己的路径产生。助手能直接操作、插件可请求宿主操作与当前软件不支持的完整对照见[插件可组合能力清单](plugin-capability-inventory.md)。

## 版本与兼容声明

- `api_version` 是整数。宿主声明**支持集合**，当前为 `{1, 2, 3, 5, 6, 7}`；插件声明的版本必须落在集合里，不能因为主程序小版本接近就认定兼容。4 已移出：入场点集从 API 5 起必须带每粒子落位进度，声明 4 的插件由同一套判定直接拒绝。API 6 在保留 API 1、2、3、5 行为的基础上新增 `PluginHostV6`，提供可调用动作、数值任务、只读块读取与结果校验。API 7 在 API 6 基础上新增 `PluginHostV7`，提供由主程序执行的 `create_axis_slices`（见「宿主三向切片（API 7）」）；声明 `host_axis_slices` 能力的插件必须同时声明 `api_version` 不低于 7，否则按同一套判定拒绝并说明需要接口版本 7。
- `requires_app` 是裸版本（如 `1.12.2`）时按精确版本匹配，旧清单原样解释、不自动放宽；带运算符时按 [PEP 440 范围](https://packaging.pypa.io/en/stable/specifiers.html)解析，例如 `>=1.9.0,<2.0.0`。范围写法只有 1.12.2 起的主程序能解析：更早的主程序仍按精确匹配比较，看到范围声明会直接判为不兼容，因此放宽范围要配合新版主程序发布。
- `capabilities` 里每一项都必须由宿主支持，缺一不可：

| 能力 | 含义 |
|---|---|
| `opacity_multiplier` | 提交沿能量轴的不透明度倍率（API 1） |
| `data_snapshot_2d` | 抓取已完成二维结果的只读快照（API 2） |
| `analysis_task` | 提交后台分析任务（API 2） |
| `result_curve_1d` | 交回一维曲线，由宿主建结果页（API 2） |
| `integration_action` | 向视图右键的「处理分析」子菜单注册动作（API 3） |
| `derived_result` | 基于宿主冻结的空间来源与逐页时间区间做派生计算（API 3） |
| `plugin_settings` | 在插件管理里该插件条目后的「设置」入口提供设置界面与默认值（API 3） |
| `volume_intro_overlay` | 加载数据后播放一次体数据入场叠加层，粒子落位即点亮真实体素（API 5） |
| `volume_transition_overlay` | 裁剪 / 裁空之后播放退场、切回来源页时播放吸回：被去掉或新出现的体素以蜂群形式过渡（API 5） |
| `volume_migration_overlay` | 平铺多视图下裁剪 / 裁空新建三维视图时，保留的体素从来源视图定向流出、再从目标视图边界涌入落位（API 5） |
| `host_axis_slices` | 由主程序从当前显示的三维主页一次冻结来源并生成 XY、XZ、YZ 三张切片（API 7，要求接口版本不低于 7） |

`capabilities` 仍须是非空列表且每一项都由宿主支持；API 6 的可调用动作由 `Plugin.numeric_actions()` 声明，不另设能力标识，清单声明 `api_version: 6` 时宿主向插件提供 `PluginHostV6`；清单声明 `api_version: 7` 时宿主提供 `PluginHostV7`。

安装、启动加载、构建脚本、官方目录筛选与主程序升级评估共用同一套判定函数（`bandscope.extensions.compat`），同一份声明到哪儿都是同一个结论和同一句原因。构建脚本会在打包前用当前宿主核对一遍：不通过就不出包。

插件版本号必须是可排序版本（PEP 440）。历史遗留的非标准版本仍可在本地登记表与界面上如实展示，但不参加在线“最新版本”比较。插件代码、资源、入口或兼容声明有任何变化都要提升插件版本：同一 id/version 的内容一经发布不可更改，安装事务会直接拒绝同版本不同内容的包。

## 按能力开发

### 渲染效果（API 1）

上下文、面板注册、刷新请求、页面状态与不透明度倍率。面板挂到 3D 场景的「外观」页，只在三维视图显示。

### 分析任务（API 2）

最小能力范围固定为「当前已完成的 **2D 数值结果** → 后台纯数值计算 → 新增 **1D 结果页**」：

```python
class Plugin(Plugin):
    def create_panel(self, host: PluginHostV2):
        panel = MyPanel(host)          # 面板挂在「外观」页，只在 2D 结果页显示
        return panel

def run_job(snapshot, params, cancel):        # 纯数值，工作线程里执行
    cancel.raise_if_cancelled()               # 协作取消检查点
    return AnalysisCurve1D(x=..., y=..., x_label="E", x_unit="eV", title="...", params=params)

# 面板里：
snapshot = host.capture_analysis_input()      # AnalysisUnavailable 携带可展示原因
handle = host.submit_analysis(snapshot, run_job, title="积分", params={"axis": "x"})
host.cancel_analysis(handle)
```

约定：

- `AnalysisInput2D` 的数组顺序是 `[x, y]`，`x` / `y` 与对应维度等长且保留输入方向；默认不根据坐标升降序重排，只有用户开启 E 显示翻转时，数据与能量坐标才一起镜像。`data` 与坐标都是任务独占的**只读**缓冲区。无单位元数据时 `*_unit` 为空串，宿主不会替你补 `eV` 或 `Å⁻¹`；时间轴（`delay`）例外——来源没声明单位时宿主按 `fs` 转述（实验室约定）。
- 只接受已完成（精确质量）的二维结果：预览中、计算未完成、非 2D 页，以及带**擦除区域**的裁空状态都抛 `AnalysisUnavailable`，消息可直接展示。
- 一个工作线程、最多 4 个排队任务、每个插件最多一个未结束任务。忙碌时 `submit_analysis` 返回 `None` 并提示用户，不会抛给插件。
- 取消是协作式的：还没开始的任务直接出队，正在跑的在你自己的检查点退出。宿主**不会**强制结束线程。
- 结果由宿主校验：x/y 必须一维、非空、等长，x 必须有限，y 允许 `NaN` 表示缺测但拒绝无穷值（缺测不会被伪造成 0）。通过后宿主按来源关系建 `plugin_curve` 结果页，记录插件 id/版本、参数与快照修订号，**不强制切页**，也不会在插件停用后删除已生成的结果。
- `Plugin.on_analysis_finished(handle, status, detail)` 是可选回调（`succeeded` / `failed` / `cancelled`），默认什么都不做；API 1 插件不会因为这个钩子被迫实现新方法。
- 加载新数据、关闭来源页、用户取消或退出应用都会请求取消；完成回调会再核对数据代次，过期结果直接丢弃。
- API 2 卡片与普通 3D 渲染插件卡片分开登记，但都挂载到「外观」页（`page_render`），仍只在二维结果页显示。主窗口通过 `session.mount_analysis_cards(self.page_render)` 挂载，插件宿主内部适配卡片接口；插件的 `create_panel()`、提交和取消接口不变。

扫描轴通过可选 `scan_axis` 字段补充，不改变既有调用：`PluginContext`、`AnalysisInput2D` 与 `DerivedInput2D` 均可携带 `ScanAxisSpec`。其中 `values` 是完整原始顺序的只读坐标，`scan_type` 为 `time / angle / temperature / custom / unknown`，`name` 与 `unit` 是实际显示名和单位，`frame_index` / `value` 指向当前帧，`interval` 是当前页选择的物理上下限。`PluginContext` 另提供 `scan_type / scan_name / scan_unit / scan_value / scan_range` 便捷属性；无扫描轴时这些字段为 `None`。只有时间类型在缺单位时按 `fs` 转述，其他类型不补猜单位。

### 派生结果与集成动作（API 3）

最小能力范围固定为「当前页视图右键的处理分析动作 → 宿主冻结空间来源并继承时间区间 → 插件同步计算 → 宿主建派生结果页」，
当前用于把 EDC 瀑布图这类「来源页 + 参数 → 曲线族」的功能移出主程序：

```python
class Plugin(Plugin):
    def integration_actions(self):
        return (IntegrationAction("create", "EDC瀑布图", order=20.0),)

    def compute_derived_result(self, source: DerivedInput2D):   # 纯数值，宿主线程内同步执行
        ...                                                     # 失败抛 ValueError（消息可直接展示）
        return DerivedWaterfallResult(k=..., sample_indices=..., energy=...,
                                      raw_curves=..., curves=..., title=...,
                                      plot_title=..., params={"k_step": 0.02})

    def create_settings_panel(self, host):        # 插件条目后「设置」入口弹出的对话框里的 QWidget
        return MySettingsPanel(host)

    def export_settings(self): ...                # 当前设置状态
    def restore_settings(self, state): ...        # 恢复保存的默认值（容忍缺失字段）
```

约定：

- `integration_actions()` 报出的动作键以 `插件ID:动作ID` 进入 2D／3D 视图右键的「处理分析」子菜单；动作 ID 必须跨版本稳定，展示文本可以改。菜单内容按当前页型与来源过滤后合并内置项与插件动作，统一按 `order` 升序排布（同值再按显示文本与键排序）：内置项只有能级态密度（`builtin:energy_dos`，10.0）与二阶导（`builtin:second_derivative`，40.0）；切片内强度积分（`builtin:slice_dos`）不在该右键菜单中，只能由画布按钮或助手 `create_result` 进入。EDC 瀑布图示例为 20。菜单每次打开都重新查询，不用菜单下标或显示文本分派。
- 宿主内部由主窗口的 `_append_analysis_actions(menu)` 在视图右键菜单中挂载「处理分析」子菜单，读取当前活动页并调用 `_integration_actions_for_parent(page_id)` 取得 `(key, label, order)`；动作 `QAction` 带稳定键数据并直接连到 `_on_page_create_requested()`，后者负责激活、复核与分派。页面树不再提供该入口，也没有 `page_create_requested` 信号或 provider 转发。
- 只有插件处于 ready，且当前页为无擦除区域的 **X/Y 积分页**（或其矩形裁剪结果）时才显示动作；主页、E 积分、其他结果页都不显示。视图右键只作用于当前活动页。
- 宿主内部以 `PluginSession.can_freeze_source(spec)` 转发 `DerivedPageController.can_freeze_source(spec)` 做页型、积分轴和擦除区域的轻量过滤；打开菜单不冻结数据、不弹窗也不试算。点击后先激活目标父页并重新校验，再走 `PluginSession.invoke_integration_action()` 与 `DerivedPageController.invoke_action()` 的完整创建链路，`invoke_action` 签名不变。
- 执行动作时宿主冻结该 **目标父页**为 `DerivedSource2D`：空间积分范围、裁剪范围与数据域在创建时固定；新派生页继承来源页当前时间区间，之后在本页独立编辑并重算。带**擦除区域**的来源按分析插件同样的契约拒绝。
- 新捕获的 `control_state` 不再写入 `data_process` / `combo_other`；恢复旧复现文件时忽略旧下拉选择，绝不把它当作一次创建命令。已有派生结果页、科学参数和 `source_module="data_process"` 来源标识继续兼容。
- `DerivedInput2D` 给出只读的二维数组 `[采样轴, 曲线轴]`、坐标、单位、完整未裁剪轴（自动步长与裁剪后缀的依据）与来源元数据。**V3 的输入与结果一律使用原始坐标排列**：E 轴翻转只是显示镜像，由宿主在渲染与出版出口应用一次；数值导出与插件看到的数据始终是原始排列。
- 结果由宿主校验：`k` / `sample_indices` / `energy` 一维等长且有限，曲线形状与坐标一致，采样身份必须落在完整动量轴内，曲线允许 `NaN` 但拒绝无穷值。`curves` 是显示用归一化曲线，`raw_curves` 是导出用原始强度，`title` 用于页面名，`plot_title` 是绘图/出版用的 ASCII 安全标题（为空时回退 `title`）。
- 创建与参数更新都**先验证计算结果再提交页面状态**：失败时创建不建页、更新保留上次成功结果并在图上标注；自动标题只更新底层默认名，用户改过名时保留显示名。
- 二维采样与归一化在体数据就绪后同步执行，结果按（空间来源、本页时间区间、数据修订、旋转、逐页参数）缓存；其他页激活后回来重算。
- `host.defaults()` / `host.set_defaults(values)` 读写按插件 ID 保存的「新建默认值」，与逐页参数分离，保存立即对之后新建的页面生效；`host.current_derived_page()` / `host.update_current_derived_page(params)` 供插件查询与更新当前派生页。
- 设置面板的入口在插件管理「已安装」列表的条目末尾：声明 `plugin_settings` 能力的插件才有「设置」按钮，点击后弹出该插件自己的设置对话框；未加载（停用、待重启、加载失败、只读、待卸载）的插件按钮显示但禁用并说明原因，宿主不为未加载的插件导入代码。
- 面板由宿主在打开对话框时创建（先按已保存的默认值复位插件状态再构建），关闭对话框即释放；同一插件同时只开一个对话框，关闭时未保存的改动丢弃，下次打开按已保存默认值重建。
- 「保存为新建默认值」由宿主按插件 ID 存进本机设置，具体影响由插件自行解释；「应用到当前结果页」只对声明派生能力（`DERIVED_CAPABILITIES`）的插件显示。
- 插件不直接创建页面、不绘图、不导出：结果页由宿主登记，绘图、裁剪、出版与数值导出都由宿主按自己的路径产生。

### 体数据入场叠加层（API 5）

最小能力范围固定为「宿主在体数据就绪后发起一次入场 → 插件按进度交回纯数据点集与每粒子落位进度 → 宿主校验、绘制，并在粒子落位的位置逐体素点亮真实体素」：

```python
class Plugin(Plugin):
    def volume_intro_point_count(self) -> int:      # 0 表示不参与；宿主按 256~200000 裁剪
        return 60000

    def volume_intro_duration(self) -> float:       # 秒；宿主按 0.2~10 裁剪
        return 2.2

    def on_volume_intro_started(self, source: VolumeIntroSource) -> None:
        ...                                          # 准备粒子常量；失败只让这次不播放

    def volume_intro_frame(self, source, progress):  # 纯函数：同一进度得到同一帧
        return VolumeIntroPoints(positions=..., landing=..., scalars=...,
                                 opacity=1.0, size=1.0, shape="cube")

    def on_volume_intro_finished(self, source, *, completed: bool) -> None:
        ...                                          # completed 为假表示被跳过、取消或出错

# 面板里：
started = host.replay_volume_intro()                 # 对当前三维视图里的数据体再播一次
```

约定：

- 入场由宿主发起（加载新数据后的第一次三维渲染），插件不能自行开始；面板里的「重播」通过 `PluginHostV5.replay_volume_intro()` 请求宿主。返回 False 只表示这次没有开始播放：不是三维视图、没有可渲染的体数据、插件未声明该能力、揭示通道挂不上，或第一帧就失败。
- `VolumeIntroSource` 给出数据体几何（`shape` / `spacing` / `origin` / `extent` / `center` / `half_diagonal`）、页面标识，以及宿主抽样出的只读 `targets`（场景世界坐标）与 `weights`（显示位置 0~1）。插件拿不到整块强度数组，也不必自己换算场景坐标。
- `targets` 与 `weights` 是宿主为本次入场独占准备的只读缓冲区，插件改不动；把 `weights` 原样作为 `scalars` 交回时，粒子落在目标体素上的颜色与体渲染一致。
- `VolumeIntroPoints` 只含数据：位置 `(N, 3)`、与点数等长的**落位进度 `landing`**（0~1）、与点数等长的显示位置标量、整层不透明度、相对体素边长的尺寸倍数与形状（`cube` / `point`）。宿主先校验再渲染：形状不对、含非有限值、点数超过 `max_points`、`landing` 缺失或长度不符都会让本次入场结束（`VolumeIntroError`）。
- **`landing` 从 API 5 起必填**：它是该粒子在时间线的哪个进度精确到达自己的目标体素。同一粒子在一次入场里的落位进度必须保持不变；第 0 帧的点数必须等于 `source.point_count` 且顺序与 `targets` 一一对应——宿主用第 0 帧的 `landing` 给每个可见体素定到达时间（最近粒子的落位进度，再按距离略微延后）。第 0 帧在动画时钟开始之前先取一次（绑定到达场并画出第一帧），时钟从第一帧画完之后才开始走；之后每帧按进度调用一次。
- 入场期间真实体素始终由同一个体渲染器绘制：宿主把二分量 alpha 通道挂到体渲染上，第二分量从 0 开始，按到达时间逐体素写入「基线不透明度 × smoothstep((进度 − 到达时间) / 0.06)」，每帧只改写本帧进入淡入带的体素。粒子在自己的落位进度之后用同样的宽度淡出，于是粒子落位与体素点亮是同一段过渡；进度到 1 时全部可见体素完全点亮，并把完整基线写回第二分量（基线不透明度低于可见阈值、没参与揭示的体素也恢复），所以最后一帧就等于正常画面；随后通道摘掉、恢复入场前的接线并补渲染一帧。
- 与平带插件的 alpha 通道、局部增强共存：基线取体渲染会话当前的结果，揭示只做乘法；入场期间会话重绘（改色阶、开关平带插件）会按新基线重写当前揭示。
- 粒子落位时的不透明度由宿主按目标体素的等效不透明度校准（增益上限 8 倍），蜂群落位后的总亮度与真实数据体一致；整层不透明度恒为 1，淡出由逐点 alpha 完成。点精灵的像素大小按相机换算成体素在屏幕上的大小。
- 形状按本次入场的粒子总数判定：超过 6 万粒子直接用点精灵，粒子落位淡出、在场数变少时不会中途换形状；立方体连续 3 帧绘制超过 50 ms 时宿主自动降级为点精灵。
- 取消条件：三维视图里开始交互、离开三维视图、换数据或面板重置、场景重建或数据更新、会话关闭。取消与出错都会调用一次 `on_volume_intro_finished(..., completed=False)`，并把揭示通道摘掉、体素不透明度恢复到基准。
- 体数据超过 4800 万体素或揭示通道挂不上时本次入场不播放（插件仍会收到一次 `on_volume_intro_finished(..., completed=False)`）。
- 叠加层只存在于主三维视图，不参与相机取景，也不进入出版图与数值导出。

### 体数据过渡叠加层（API 5）

宿主在新页的三维视图首帧渲染之后发起一次过渡：退场（`"exit"`，被去掉的体素散出视野外）与吸回（`"enter"`，新出现的体素被吸回并逐体素点亮）。插件实现五个钩子（默认不参与）：

```python
class Plugin(Plugin):
    def volume_transition_point_count(self, kind) -> int: ...   # 0 表示不参与该方向
    def volume_transition_duration(self, kind) -> float: ...
    def on_volume_transition_started(self, source) -> None: ...
    def volume_transition_frame(self, source, progress): ...     # 返回 None 立即结束
    def on_volume_transition_finished(self, source, *, completed) -> None: ...
```

约定：

- 宿主用当前渲染上下文与「另一侧」的最小上下文算出缺失体素掩码（`bandscope.core.crop_model.missing_samples_mask`），只在这些体素里按显示亮度抽样；掩码算不出来（两侧完整形状不同、紧凑数组放不进完整网格）或没有可抽样的体素时这次过渡不播放。
- `source.kind` 给出方向；`shape` / `origin` 描述目标体素所在的那套网格（退场时是来源页的网格），插件据此决定散开范围。
- 点集与入场同一套校验：`landing` 必填（退场不使用，填 0 即可），`alpha` 可选——给出时宿主按逐点不透明度乘进颜色。
- 退场只画粒子，不挂揭示通道；吸回挂带掩码的揭示通道：只有新出现的体素从 0 点亮，其余体素全程保持基线，进度 1 时写回完整基线并摘掉通道。
- 取消条件与入场相同（交互、离开三维视图、换数据、面板重置、场景变化、旋转预览、会话关闭）；取消与出错都会调用一次 `on_volume_transition_finished(..., completed=False)`。
- 过渡由宿主在裁剪 / 裁空与页面激活时发起，插件不能自行开始，也没有重播入口。

### 体数据双视图迁移叠加层（API 5）

平铺多视图下裁剪 / 裁空并新建三维视图 V2 时，宿主先尝试双视图定向迁移：来源视图 V1 里保留进 V2 的体素沿「通往 V2」的方向流出并被 V1 掏空，随后从 V2 朝向 V1 的一侧涌入并逐体素落位；视图之间的空隙不出现体素，V1 被掏空的部分最后无粒子平滑长回。插件声明 `volume_migration_overlay` 才参与，否则退回单视图过渡。插件实现五个钩子（默认不参与）：

```python
class Plugin(Plugin):
    def volume_migration_point_count(self) -> int: ...   # 0 表示不参与迁移
    def volume_migration_duration(self) -> float: ...    # 秒；宿主按 0.4~5.0 裁剪
    def on_volume_migration_started(self, source) -> None: ...
    def volume_migration_frame(self, source, progress): ...  # 全局进度；None 立即结束这一端
    def on_volume_migration_finished(self, source, *, completed) -> None: ...
```

约定：

- 一段迁移由两端组成：`"migrate_out"`（V1 里保留的体素沿流向拉出）与 `"migrate_in"`（同一批体素从 V2 边界涌入并落位）。宿主对两端各调用一次 `on_volume_migration_started` / `on_volume_migration_finished`，两端的 `source_token` 分属两个视图、彼此不同；插件必须让两份状态同时存活，不能像单槽那样互相覆盖。
- 迁移时 `VolumeIntroSource` 额外给出三个**带默认值**的可选字段：`flow_direction`（单位世界向量；流出指向目标视图边界，涌入指向从来源视图飞入的方向，`None` 表示没有方向信息）、`flow_distance`（沿流向保证穿出 / 源自视口边界外的世界距离，`0` 表示宿主未估算）、`flow_phase`（本端在全局迁移时间轴里的起止窗口，默认 `(0.0, 1.0)`）。三个字段都有默认值，旧插件与旧构造调用不受影响。
- `volume_migration_frame` 收到的是整段迁移的**全局进度**（0~1），不是本端窗口内的局部进度；插件用 `flow_phase` 换算到自己的时间窗口。实现同样应当是 `(source, progress)` 的纯函数。
- 点集校验与入场、过渡同一套：`landing` 必填（流出不使用，填 0 即可），`alpha` 可选。涌入端第 0 帧的 `landing` 与 `targets` 一一对应，宿主据此在 V2 里绑定到达场、逐体素点亮；流出端宿主只画粒子，粒子离开视口后剔除。
- 宿主负责两视图的掏空与长回、双端叠加层、时钟与成对收尾；插件只交回纯数据，不接触 VTK、视图几何或时钟。任一端被取消或出错都会成对调用一次 `on_volume_migration_finished(..., completed=False)`。
- 未声明 `volume_migration_overlay` 的插件不会收到迁移钩子；`SUPPORTED_API_VERSIONS` 为 `{1, 2, 3, 5, 6}`（API 5 行为不变，新增能力与字段都是向后兼容的加法）。

### 可调用动作与数值任务（API 6）

API 6 由 `PluginHostV6` 提供，旧 API 1、2、3、5 的行为保持不变。插件通过覆盖 `numeric_actions()` 声明动作、通过 `compute_numeric_action()` 提供纯数值实现，让 Agent、MCP 与宿主界面可以按声明分派；完整动作 id 为 `plugin:<plugin_id>:<action_id>`。

```python
from bandscope.extensions.api import (
    Plugin as BasePlugin, PluginAction, ActionParameter, AnalysisCurve1D,
)

class Plugin(BasePlugin):
    def numeric_actions(self):
        return (
            PluginAction(
                action_id="shift_curve",
                inputs=("curve",),
                params=(ActionParameter("offset", type="number", unit="a.u.",
                                        default=0.5, minimum=-5.0, maximum=5.0),),
                output="curve",
                side_effect="creates_page",
                title="平移曲线",
            ),
        )

    def compute_numeric_action(self, action_id, inputs, params, cancel, progress):
        cancel.raise_if_cancelled()
        source = inputs[0]
        axis = source.axis("x")
        result = AnalysisCurve1D(
            x=axis.values,
            y=source.data + float(params["offset"]),
            x_label=axis.label or "E", x_unit=axis.unit or "",
            y_label="Shifted", y_unit="a.u.",
            title=str(source.page_title or "曲线") + " shifted",
            params=dict(params),
        )
        progress(1.0, "done")
        return result
```

约定：

- **动作声明。** `PluginAction(action_id, inputs=("curve",), params=(), output="curve", side_effect="read_only", title="", description="")`，也可返回映射，字段允许 `action_id`、`inputs`（或 `input_kinds`）、`params`（或 `parameters`）、`output`（或 `output_kind`）、`side_effect`（或 `side_effects` 首项）、`title`、`description`。
  - `action_id` 是局部 id，匹配 `[a-z][a-z0-9_]{0,47}`，不含冒号；完整 id 必须形如 `plugin:<plugin_id>:<action_id>`。
  - `inputs` 为 1–4 个输入类型，取值 `curve` / `curves` / `map2d` / `volume3d` / `volume4d`；`output` 为其中一种。
  - `side_effect` 取值 `read_only` / `creates_page` / `writes_file`：`creates_page` 只适用于 `curve`/`curves`/`map2d`，`writes_file` 只适用于 `volume3d`/`volume4d` 且三维、四维输出必须声明 `writes_file`；`read_only` 不建页也不写文件。
  - `ActionParameter` / 参数字典字段：`name`、`type`（`number` / `integer` / `boolean` / `string` / `choice`）、`unit`、`default`、`minimum`、`maximum`、`choices`、`required`、`description`。宿主按声明校验参数、拒绝未知字段并补齐默认值；声明不合法的动作不会被列出或分派。
- **计算入口。** `compute_numeric_action(action_id, inputs, params, cancel, progress)` 收到插件自己的局部 `action_id`、按声明顺序排列的只读 `NumericInput` 元组、校验并补齐默认值后的纯数据 `params`、协作取消令牌 `cancel`（`cancel.cancelled` / `cancel.raise_if_cancelled()`）与进度回调 `progress(fraction, message="")`。返回与声明 `output` 一致的结果对象：`curve` → `AnalysisCurve1D`，`curves` → `NumericCurvesResult`（1–12 条 `NumericCurveSeries`），`map2d` → `NumericMap2D`（`data` 形状为 `(len(x), len(y))`），`volume3d` / `volume4d` → `NumericVolumeResult`（轴角色分别为 X/Y/E 与 X/Y/E/T）。`work` 参数或覆盖入口也可用于宿主管理的数值任务。
- **数值任务接口（`PluginHostV6`）。**
  - `capture_numeric_input(kind, *, source_id="", page_id="", ranges=None, frames=None, reference_frames=None, output_kind=None) -> NumericInput` 抓取授权来源的只读输入（`curve` / `curves` / `map2d` / `volume3d` / `volume4d`），包含只读数组、`NumericAxis`（角色／标签／单位／来源）、系列标签、页面与快照标识、范围、扫描帧、参考帧、扫描轴等元数据。
  - `submit_numeric_task(action_id, inputs, params=None, *, work=None, title="", timeout=None, trial=False) -> NumericTaskHandle` 由宿主在工作线程运行一次已声明动作并管理进度、取消、超时与资源限制；`cancel_numeric_task(handle)` 请求取消，`numeric_task_status(handle)` 返回 JSON 安全的状态／进度／消息／错误码摘要，句柄支持 `wait`／`result`／完成回调与异步等待。默认超时 60 秒，同时最多 8 个任务；取消与超时都会丢弃迟到结果。旧实例被替换后其宿主桥接封口，旧任务不能继续提交结果。
- **分块读取与资源估算。** 体数据 `NumericInput` 默认由宿主惰性持有：捕获时不复制整个窗口，只有访问 `data` 时才按需物化整个窗口；插件通常应使用 `blocks(axis, size, *, overlap=0, cancel=None)`，按轴逐块读取只读 `NumericBlock`（`index`、`axis`、`start`／`stop` 闭区间局部下标、`data`、`axis_values`），并在循环中检查取消。四维体数据的扫描轴 `T` 永远不会被切开：请求沿 `T` 分块时 `size` 被忽略，只返回一个包含全部已选扫描帧的块（`start=0`、`stop=len(frames)-1`）；跨帧联合计算因此保持完整扫描序列。宿主在抓取体数据输入前按声明输出估算输入、临时、输出与重开内存及磁盘余量（复用体数据分块与资源估算），超限时返回 `resource_limit`，不会先读取整块数据；输入／输出上限 512 MiB，一维／坐标点数上限 200,000，曲线组最多 12 条，二维单元格上限 4,000,000。
- **输出校验与登记。** 宿主校验形状、秩、坐标严格单调且有限、单位与标签、有效值（允许的 NaN 规则、拒绝无穷）与大小上限，错误码包含 `output_wrong_kind`、`output_wrong_shape`、`output_non_monotonic_coordinates`、`output_non_finite_coordinates`、`output_non_finite_values`、`output_invalid_axes`、`output_invalid_unit`、`output_invalid_label`、`output_empty`、`output_too_large`、`output_invalid_params` 与 `result_register_failed`。页面类输出登记为带来源、插件版本、动作 id、参数摘要与绑定页面／快照／帧／范围的结果页；三维、四维输出由宿主先写临时文件、重开核对、不覆盖地提交为新 NPZ，校验后打开为独立数据源，原数据源保持不变。`trial=true` 只做计算与校验，压制建页与写文件副作用。
- **分派与可见性。** 宿主对已加载插件提供 `list_actions()`、`describe_action(action_id)`、`run_action(...)`（Agent／MCP 工具分别为 `list_plugin_actions`、`describe_plugin_action`、`run_plugin_action`）；只有当前已加载且动作声明通过校验的 API 6 插件出现在列表与分派中。常见错误码：`invalid_action_id`、`unknown_plugin`、`unknown_action`、`plugin_not_loaded`、`undeclared_capability`、`wrong_input_kind`、`invalid_params`、`input_unavailable`、`task_busy`、`cancelled`、`timeout`、`resource_limit`、`plugin_error`。
- 数值结果与页面输出沿用统一的结果约束：单位只如实转述、不自动补 `eV`／`Å⁻¹`（时间轴缺省 `fs`）；绑定页面轴的动作参数或输出若声明 `axis_unit`，必须与页面轴单位一致。

### 宿主三向切片（API 7）

API 7 由 `PluginHostV7`（继承 `PluginHostV6`）提供，API 1、2、3、5、6 的行为不变。插件在 `plugin.json` 声明 `api_version: 7` 与能力 `host_axis_slices` 后，可在自己的面板里放一个按钮，由主程序从同一张三维图生成 XY、XZ、YZ 三张切片。

```python
from bandscope.extensions.api import Plugin as BasePlugin, PluginHostV7

class Plugin(BasePlugin):
    def create_panel(self, host):        # 声明接口 7 时 host 是 PluginHostV7
        ...
        button.clicked.connect(lambda: host.create_axis_slices())
```

约定：

- **来源限制。** `create_axis_slices(page_id=None, *, planes=("xy", "xz", "yz"), show=True, trial=False)` 只接受**当前活动数据源里当前正在显示的三维主页**：`page_id` 省略时取当前页，给出时必须等于当前显示页。跨数据源或非当前页一律拒绝（`inactive_source` / `not_current_page`），不会用别的数据源计算，也不会把结果登记到别处。后台调用（`show=False`）同样受此限制；要处理别的页面，需先由用户切过去。
- **一次取源。** 主程序确定三维图、裁剪范围、旋转角、帧与时间区间，只冻结一次来源快照，三张切片都从这份快照构造；不会连续操作当前画面三次（第一张切片会改变当前页面）。
- **登记与显示。** 三张结果页登记在原数据下。`show=True` 时视图有空位就为结果开视图；满六格时页面仍保留在页面列表，该项标记 `max_views` 并给出白话原因。`show=False` 只登记，不切页、不开视图。
- **失败与重试。** 顶层失败时 `slices` 逐项给出 `code` 与 `message`；中途失败时 `completed_planes` 与 `failed_planes` 标明已完成与失败的方向，可用 `planes` 只重试缺少的部分。
- **试用。** 试用中的实例（含已安装插件被试用替换时）由主程序自动识别，不建页、不写文件，回执标明未登记；`trial=True` 仍可显式声明。
- **错误码。** `stale_instance`、`plugin_not_loaded`、`undeclared_capability`、`invalid_params`、`input_unavailable`、`not_3d_page`、`not_current_page`、`inactive_source`、`crop_empty`、`slice_failed`、`result_register_failed`；过期实例也返回结构化回执，不抛异常。
- 插件只向主程序请求操作，拿不到主窗口引用，不直接改原始强度或控制渲染内部对象。

助手可执行的操作、插件可请求的操作与当前不支持项的完整对照见[插件可组合能力清单](plugin-capability-inventory.md)。

## 插件工程、试用与安装

可信源码（开发者手写或 Agent 制作）走同一套标准插件协议、工程目录和试用规则。**源码会在 BandScope 进程内执行，拥有当前用户的文件、网络等权限。** 会话与模块隔离只用于管理版本，无法限制 Python 权限；每次首次加载和重载都必须由用户核对完整源码后确认。

### 工程目录

- 制作工程默认保存在 `%LOCALAPPDATA%\BandScope\plugin-projects\<plugin_id>\`（测试可用 `BANDSCOPE_PROJECT_ROOT` 覆盖），是一份可编辑源码树，含标准 `plugin.json`、Python 源码、界面资源与 README。工程可以直接在对话的「插件制作」模式创建，也可以在「设置 → 应用管理 → 插件管理」上方「从文件夹导入」复制已有目录；导入先复制到临时副本，检查清单、入口、路径、链接、大小与依赖后再原子提交，原目录保持不变，目标已存在时不覆盖也不改插件 ID，且不会自动加载。
- 每次成功创建、导入、写入、删除与恢复会在 `.revisions/<plugin_id>/<编号>/` 留下完整快照（最多保留 50 份），`.index.json` 记录修订、导出／安装历史与本地源码关联；扫描工程只读清单和索引，不导入 Python。写入前核对基线摘要，文件被外部改动或另一窗口同时编辑时返回 `conflict` 与差异而不覆盖；检查失败不加载，可恢复编辑。
- 会话与工程分开保存：关闭聊天或删除会话不删除工程；结束试用、卸载或删除工程也不删除已安装副本。
- **用户操作边界。** 安装、导出、选择外部文件夹只由用户在界面点击触发；Agent 工具只能查询公开 API、创建／查找／读写／删除当前工程文件、查看差异、静态检查、合成自测、加载与重载，不能自行安装或导出。

### 试用与实例生命周期

1. 在 Agent 窗口「插件制作」模式加载或重载工程，或在插件管理导入后选择「试用」。每次首次加载和每次重载都要确认本次源码修订。试用只在当前窗口有效：不写正式安装登记表、不写正式版本的健康或回滚记录，重启不会因制作目录里有源码而自动运行。
2. 每个插件 ID 同时只挂一个实例。制作工程与已安装插件同 ID 时，试用会临时替换当前窗口的运行实例，保留正式安装记录与源码；结束试用后重新挂接原安装版本。加载前先静态检查并复核内容摘要，再停止旧任务、释放旧面板与实例；每次成功加载保留一份已确认内容副本，新版本加载失败时自动恢复上一版，恢复也失败则如实显示「未运行」并可重试。
3. 在编辑器或 Agent 中保存修改后点「重载」；试用中不要求每次改版本号，安装或导出时才按下面规则自动提升补丁版本。预检或确认失败时旧实例继续运行。
4. 结束试用或关闭主窗口会释放试用实例；源码、已生成的数值结果与其他插件保留。宿主检查清单、入口、依赖与兼容性：目录最多 512 个文件、共 64 MiB，不支持符号链接和联接点，忽略 `.git`、`__pycache__` 及 Python 字节码。确认前后按相对路径和内容核对 SHA-256，实际导入使用独立临时副本。用包内相对导入和 `__file__` 定位资源，不要把持久数据写回副本；每次重载和每个窗口有独立的模块名。

### 合成自测约定

插件工程可带可选的受限进程数值测试，供 `test_project` 和插件卡的测试状态使用：

- `tests/selftest.json` 声明测试（schema 1）；`tests/selftest.py`（或由 `entry` 指定的工程内相对 `.py` 路径）提供入口函数 `run(inputs, params) -> dict`。
- `selftest.json` 字段：`schema=1`、`entry`（默认 `tests/selftest.py`）、`function`（默认 `run`）、`timeout`（1–30 秒，默认 20）、`tests`（1–16 个互异名称用例）。每个用例含 `name`、`inputs`（名称 → 标量或嵌套数值列表，转 float64）、`params`（JSON 对象）、`expected`（名称 → 非空期望数值数组）与可选 `rtol`／`atol`（默认 `1e-6`／`1e-9`）。合成输入直接写在 JSON 的 `inputs` 中，不要把测试数据命名为 `.npz`／`.csv`（打包时会排除）。
- 运行前先做静态检查，再把当前工程复制到临时工作目录，在受限进程（Windows AppContainer + Job Object，只使用合成数据，不读取实验数据，不降级为普通 Python）逐用例执行。测试结果写入 `result.npz`，经 `worker_output` 校验（float64、形状与期望一致、不允许对象 dtype 或额外字段、拒绝无穷）后与 `expected` 用 `allclose(..., equal_nan=True)` 比较。`tests/selftest.json` 与测试入口 `.py` 文件符合打包白名单，会随标准包一起分发。
- 没有 `tests/selftest.json` 的工程不做数值测试：`test_project` 返回 `state="not_run"` 并列出实际完成的静态检查，不伪造通过；隔离不可用时返回 `state="not_run"`、`error_code="isolation_unavailable"` 与原因；失败时返回 `state="failed"`、`error_code="test_failed"` 和每个用例的精简原因。测试状态只对应当前工程内容摘要，内容改变后旧结果不再沿用。

### 实例退出约定

- 宿主在替换前停止接收旧实例请求，关闭其设置窗口、移除卡片、结束动画并使派生缓存失效。每个成功创建并接管的实例只调用一次 `release()`，之后宿主不再向它派发事件。试用加载、重载与结束同样走这一替换约定；加载失败回退到上一内容副本或原安装版本。
- 在 `release()` 中断开宿主信号、停止定时器并释放自管资源。不得遗留后台线程、其他模块里的全局引用或 `atexit` 回调。
- 后台分析要定期检查 `CancelToken`。任务超时后宿主保留模块直至工作函数退出。卸载会在任务结束后自动收尾，重载需待退出后再次确认。

## 构建和验证

```powershell
python scripts/release/build_plugin.py flat_band_opacity --output-dir release
python scripts/release/build_plugin.py integral_demo --output-dir release
python scripts/release/build_plugin.py edc_waterfall --output-dir release
# 蜂群插件声明 >=1.26.0,<2.0.0；宿主版本低于声明时，构建会按同一套兼容判定拦下
python scripts/release/build_plugin.py voxel_swarm_intro --output-dir release
python -m unittest discover -s tests/extensions -t . -v
python -m unittest discover -s tests/plugins -t . -v
python -m unittest tests.integration.test_integration_context_menu tests.integration.test_plugin_derived_flow tests.integration.test_plugin_analysis_flow -v
```

打包逻辑统一由 `bandscope.extensions.packaging` 提供，命令行 `scripts/release/build_plugin.py` 直接委托该服务（安装版不调用仓库脚本，应用内导出与命令行为同一套规则）：只收白名单后缀 `.py .json .md .txt .png .svg .qss`，排除隐藏目录／缓存／字节码／实验数据／凭据／对话与历史等私有内容，条目顺序、权限位与时间固定，因此同一份内容重复打包得到同一摘要；打包时按当前宿主重新判定兼容性并重开验包（清单可解析、路径安全、入口存在、内容一致、未夹带主程序依赖）。`.bsplugin` 单独发布；基础安装包不得包含具体插件源码（两套 spec 都检查 `plugins` 模块名与源目录泄漏），宿主依赖也不重复打入插件包。`tests/extensions/test_plugin_packaging.py` 检查重复打包摘要与副作用，`tests/extensions/test_plugin_packaging_service.py` 与 `tests/integration/test_plugin_packaging.py` 覆盖白名单、重开验包、补丁版本提升、导出与干净环境安装。

## 来源验证与官方目录

- 官方包带 `.bsplugin.sig`（Ed25519，协议 1）。签名输入是「用途前缀 + 原始文件字节」，包与目录用不同前缀。宿主只用**内置公钥**验签，不看 `author` 文本、文件名或普通 SHA-256 sidecar。来源状态分三种：官方已验证、本地未验证、历史未验证（从登记表 v1 迁移而来，不自动获得官方身份）。
- 本地导入会读取同目录签名：有签名但验不过或密钥未知**直接拒绝**，不会降级成未签名包；没有签名时界面会询问用户，默认取消，确认后按包摘要记录本地信任。
- 已经装好官方已验证插件时，换成未验证来源需要单独确认，不会被静默覆盖。
- 官方目录 `plugins-index.json` 与 `.sig` 随主程序 Release 一起发布，记录每个插件版本的不可变资源地址、大小与 SHA-256；目录本身也验签，验签失败就禁用本次在线安装。缓存只保留“最后一次验证通过”的内容，低于已接受修订号的目录不会替换缓存。
- 提交安装后、重启激活前，宿主会重新核对内容摘要，磁盘内容被改动过的插件会被拒绝加载。

密钥生成、轮换与发布流程见[构建与发布](releasing.md)。

## 安装与登记表

安装、启用 / 停用与卸载都在「设置 → 应用管理 → 插件管理」内嵌页完成；选中左侧二级页即显示，不再打开独立功能窗口。「插件管理」只保留「已安装」「官方插件」两页，上方提供「打开制作目录」「从文件夹导入」，原「安装插件…」仍只安装正式 `.bsplugin` 包；已安装列表按名称／版本／状态／设置／操作分列，声明 `plugin_settings` 的插件从「设置」列打开设置对话框，操作列提供「打开存放位置」，确认关联本机源码时另有「打开源码位置」「继续修改」。旧「开发中」与「个人插件」页签及旧流程／算法库入口已下线，磁盘上已有的 `%LOCALAPPDATA%\BandScope\personal` 文件保留、不迁移也不删除。安装、启用 / 停用与卸载均重启后生效；确认操作只改登记表里的期望配置，当前会话已加载的实例保持不变；安装当前正在试用的工程时当前窗口继续使用试用实例，下次启动加载正式安装版本，来源为本地未验证。已安装内容按内容摘要不可变保存；扩展包不得包含 `__pycache__` / `.pyc`，宿主加载插件时也不会把字节码缓存写进安装目录。

登记表为 schema v2，与 v1 不混用：迁移 v1 时会留下 `registry.json.v1.bak` 备份。降级到不理解 v2 的旧版主程序之前，必须先按该备份恢复登记表与内容目录，不能让旧版实例直接读写当前登记表。

旧插件可继续导入 `plugin_api`、`theme`、`ui_controls`，这些兼容模块与新路径共享符号和模块状态，冻结构建显式包含它们。新插件统一使用公开的新路径。
