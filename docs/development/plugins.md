# 插件开发

BandScope 2.0 采用「微内核 + 随附插件」架构：所有功能插件（随附插件、官方外部插件与本地自制插件）实现同一套 `bandscope.contracts.plugin.BandScopePlugin` 接口，公共契约的唯一权威在 `bandscope/contracts/`（`CONTRACTS_VERSION = "2.0-rc1"`）。本指南对应 2.0 插件协议，旧 1.x 插件接口已清退。

## 目录与官方示例

- 随附插件共 15 个，位于 `bandscope/builtin/<id>/`，由 `bandscope/builtin/product_manifest.json` 声明：`builtin.shell`、`builtin.workspace`、`builtin.canvas`、`builtin.data`、`builtin.persistence`、`builtin.export`、`builtin.updates`、`builtin.agent`、`builtin.display_controls`、`builtin.denoise`、`builtin.crop_selection`、`builtin.local_enhancement`、`builtin.slicing`、`builtin.spectral_analysis`、`builtin.calibration`。
- 可独立安装的外部插件位于 `plugins/<id>/`，当前 4 个官方插件全部为 2.0 协议：
  - `plugins/flat_band_opacity/`：渲染显示插件。经 `ui.slot` 贡献 3D 侧栏卡片，经 `ext.volume_display_hooks` 提交沿能量轴的不透明度倍率。
  - `plugins/integral_demo/`：最小分析插件。读取当前二维结果快照，经 `core.compute` 后台积分，通过 `core.workspace.create_page` 登记 `builtin:generic_curve` 结果页。
  - `plugins/edc_waterfall/`：派生结果与自定义页插件。贡献 `canvas.context_menu` 动作、自定义页型 `edc_waterfall:waterfall`、设置页与导出格式。
  - `plugins/voxel_swarm_intro/`：体数据叠加层插件。订阅 `canvas.volume_loaded` / `canvas.volume_transition` / `canvas.volume_migration` 事件，使用声明式 `ParticleCloud3D` 叠加层。
- 每个插件目录通常包含 `plugin.json`、入口模块（`entry.py`，清单 `entry_point` 指向的类）、实现模块、`README.md`、可选的 `tests/selftest.json` 与 `tests/ui_selftest.py`、数值自测入口（如 `numeric_selftest.py`）。插件业务测试放在 `tests/plugins/<id>/`。

```python
from bandscope.contracts.plugin import BandScopePlugin, PluginContext, Disposable
from bandscope.contracts.services import CORE_WORKSPACE, EXT_AGENT_TOOLS, EXT_UI_SLOTS
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate
```

`bandscope.contracts` 中 `errors`、`plugin`、`services`、`data`、`compute`、`canvas`、`persistence`、`agent` 为纯数据模块，不导入 Qt / VTK，可独立测试；只有 `bandscope/contracts/ui.py` 允许导入 PyQt5，且导入时不创建控件或单例。插件不得直接访问主窗口私有字段、直接操作 VTK 或修改原始强度；渲染、色条、结果页、配方与导出数值都由宿主按契约路径产生。

## 清单 `plugin.json`（`manifest_version: 2`）

清单模型定义在 `bandscope/contracts/plugin.py` 的 `PluginManifestV2`，静态解析与校验在 `bandscope/kernel/manifest.py`。发现阶段不导入插件源码。独立官方包使用 `manifest_version: 2`、`api_version: "2.0"`、`requires_app: ">=2.3.0,<3.0.0"`。随附插件随宿主整体交付，不能从新版源码中单独取出安装到旧宿主。

| 字段 | 约束 |
|---|---|
| `manifest_version` | 必须为整数 `2`。 |
| `id` | 匹配 `^[a-z][a-z0-9_.-]{1,63}$`；`builtin.*` 前缀只允许 `origin == bundled` 的随附插件，外部插件使用该前缀返回 `reserved_plugin_id`。 |
| `name` | 非空字符串。 |
| `version` | 非空且为有效 PEP 440 版本号。 |
| `api_version` | 字符串，首版支持 `"2.0"`，校验允许 `2.x` 形式。 |
| `requires_app` | 非空版本声明；裸版本按精确匹配，带运算符按 `packaging.specifiers.SpecifierSet` 解析，必须接受当前宿主版本（2.0 为 `2.0.0`）。 |
| `entry_point` | 形如 `module:Symbol`；相对插件目录的入口模块文件必须存在。 |
| `description` / `author` | 可选字符串。 |
| `provides_services` / `consumes_services` | 数组；每项含 `service_id`、`version`、可选 `role`（`extension` / `core_provider`，默认 `extension`）、可选 `optional`（布尔，默认 `false`）。`provides_services` 中的 `core.*` 必须以 `role: "core_provider"` 声明，且版本满足 `SERVICE_CONTRACT_VERSION = "2.0"`。 |
| `contributes` | 可选对象，只允许 `ui_slots`、`page_types`、`canvas_tools`、`exporters`、`agent_tools`、`settings_pages`、`volume_display_hooks`、`shell_regions`、`canvas_test_surfaces`、`source_transforms` 十个键，值为字符串数组。外部插件使用 `source_transforms` 时，`requires_app` 的下限至少为 `2.0.6`（如 `>=2.0.6,<3.0.0`）。 |
| `extensions` | 可选对象。外部插件使用时，`requires_app` 的下限至少为 `2.0.6`。可声明 `defines`（自定义扩展点，须归属 `<plugin_id>:*` 或随附 `ext.*`）、`contributes`（目标点、稳定 ID、版本、接受范围）、`dependencies`（默认 `required: false` 的可选依赖，可指向 `plugin` / `service` / `extension_point`）。 |
| `permissions` | 字符串数组（声明式权限标签）。 |
| `action_access` | 版本 1。按动作 ID 选择 `manual`、`internal` 或 `external`，遗漏的动作只供手动使用。外部包须指定最低宿主 2.3.0。 |
| `selftest` | 可选对象 `{ "numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py" }`；只接受这两个白名单相对路径，文件必须存在。 |

`origin`（`bundled` / `official_signed` / `local_unsigned` / `trial`）由内核按发现路径与验签结果赋值，不取自 `plugin.json`。`plugins/flat_band_opacity/plugin.json` 的完整结构可作为官方 2.0 清单示例：

```json
{
  "manifest_version": 2,
  "id": "flat_band_opacity",
  "name": "平带增强",
  "version": "2.0.1",
  "api_version": "2.0",
  "requires_app": ">=2.3.0,<3.0.0",
  "action_access": {
    "version": 1,
    "actions": {"flat_band_opacity:set_state": "external", "flat_band_opacity:clear": "external"}
  },
  "entry_point": "entry:FlatBandOpacityPlugin",
  "description": "只改变显示用不透明度，不改动原始强度、颜色映射、色条或数据导出数值。",
  "provides_services": [],
  "consumes_services": [
    { "service_id": "core.shell", "version": ">=2.0,<3.0", "optional": true },
    { "service_id": "core.workspace", "version": ">=2.0,<3.0", "optional": true },
    { "service_id": "core.canvas", "version": ">=2.0,<3.0", "optional": true },
    { "service_id": "core.data", "version": ">=2.0,<3.0", "optional": true }
  ],
  "contributes": {
    "ui_slots": ["flat_band_opacity:card"],
    "page_types": [],
    "canvas_tools": [],
    "exporters": [],
    "agent_tools": ["flat_band_opacity:set_state", "flat_band_opacity:clear"],
    "settings_pages": [],
    "volume_display_hooks": ["flat_band_opacity.energy_opacity"],
    "shell_regions": [],
    "canvas_test_surfaces": []
  },
  "permissions": ["read_data", "canvas_interact", "workspace_read", "workspace_write", "settings_storage"],
  "selftest": { "numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py" }
}
```

## 版本兼容与旧包拦截

兼容判定统一由 `bandscope/kernel/compat.py` 提供，安装、启动发现、打包与目录筛选共用同一套规则：

- `KERNEL_APP_VERSION = "2.3.0"`，`EXTENSIONS_MIN_APP_VERSION = "2.0.6"`，`SUPPORTED_API_VERSIONS = ("2.0",)`。仅消费新操作也应写明其最低版本。对于可选能力，请分别探测服务、命令和可用性，并在缺失时禁用对应操作。
- `check_legacy` 在导入源码前拒绝缺少 `manifest_version: 2` 或使用旧版 `api_version`（整数 1–7 或等价数字字符串）的清单。`requires_app` 的有效版本范围必须包含当前宿主版本。范围不符时，宿主报告所需范围和当前版本。这两类拒绝均使用错误码 `legacy_api_unsupported`。
- 2.0 不提供 1.x 插件协议兼容层；根目录旧兼容导入模块已删除。旧 `.bsplugin` 包在 `bandscope.kernel.packaging.verify_archive` 与安装事务中同样被 `legacy_api_unsupported` 拦截；`scripts/release/build_plugin.py` 只构建 `manifest_version >= 2` 的清单。
- 同一 `id/version` 的内容一经安装或发布不可替换：`bandscope.kernel.plugin_store` 按内容摘要不可变保存，同 id/version 不同摘要会被拒绝；插件代码、资源、入口或兼容声明有任何变化都要提升 `version`。

### 谁能使用一项功能

给新作品写入 `"action_access": {"version": 1, "actions": {}}` 就能保持仅手动使用。键须是清单声明的 `agent_tools`、`canvas_tools` 或托管贡献 ID。对同一个业务动作，界面和普通插件可共用已有命令。要允许助手调用，再用 `AgentToolContribution` 绑定命令或处理函数，二选一。算法由对应业务入口承接，无需另造一个模型工具。

| 生效范围 | 手动 | 内置助手 | 本机 MCP |
|---|---|---|---|
| `manual` | 可用 | 拒绝 | 拒绝 |
| `internal` | 可用 | 依授权 | 拒绝 |
| `external` | 可用 | 依授权 | 依连接和用户授权 |

范围只给出上限。实际执行还要满足页面、来源、工程、目录、会话和操作类别的要求。通用能谱与定标入口还要核对所选算法。授权收窄后，即使持有旧工具名、控制项、任务或请求编号，也不能继续调用已撤权的动作。安装者可从「插件管理 → 已安装 → 助手权限」收紧范围。试用不会清除用户限制。变更显示名保留原 ID，新 ID 需重新选择。

已有未标记的 2.x 包按首次核实的清单和实际登记交集保留旧入口。升级前仅有命令、页面或求解器的功能没有助手调用权。新版声明覆盖兼容推断，旧声明日后新增的 ID 不继承授权。重新构建未标记的动作包时，现行打包器为包内清单写入手动默认值和最低版本。要保留旧动作对外可用，请像上面的例子一样明确列出。包内容改变须升插件版本。

## 插件基类与上下文

```python
from typing import Any, Dict, Mapping, Optional
from bandscope.contracts.plugin import BandScopePlugin, PluginContext

class Plugin(BandScopePlugin):
    def activate(self, ctx: PluginContext) -> None:
        ...  # 注册服务、贡献扩展点、订阅事件；返回的 Disposable 由 ctx 自动追踪

    def deactivate(self) -> None:
        ...  # 可选清理钩子；内核随后会封口 ctx 并逆序释放全部追踪句柄

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        ...  # 热重载后由内核调用；抛错只记录告警并保持干净默认态
```

`PluginContext` 是插件访问宿主能力的唯一入口，提供：`plugin_id`、`version`、`origin`、`is_trial`、`instance_token`、只读 `data_dir`、`logger`、`get_service(service_id, *, required=True)`、`register_service(service_id, impl, *, version)`、`contribute(extension_point, item)`、`contributions(extension_point)`、`subscribe(event_topic, handler)`、`publish(event_topic, payload)`、`track(disposable)`、`settings_store()`。

- 所有注册返回 `Disposable`（`bandscope.contracts.plugin.Disposable`，`release()` 幂等）并由上下文自动追踪；`activate()` 抛异常时内核逆序释放本次已注册的全部句柄，保证零半残留。
- `get_service` 返回带 `instance_token` 校验的服务代理；实例进入 `deactivating` / `inactive` 后，滞后回调会立即收到 `StalePluginInstanceError`（错误码 `stale_instance`），不得再修改宿主状态。
- `ctx.settings_store()` 按 `plugin_id` 隔离；内核实现把纯 JSON 值原子写入 `data_root/settings/<plugin_id>.json`。插件自有运行数据写入 `data_dir`（内核默认 `data_root/plugin-data/<plugin_id>/`）或设置存储。
- 插件通过 `ctx.data_dir` 获取当前用户数据位置，跨重启的内部引用宜保存相对路径。避免在插件内拼接 `%LOCALAPPDATA%` 或从可执行文件推断目录。外部工程、来源文件与用户选择的导出位置保持原引用。内核的 `kernel.storage_paths` 按随附插件和用途授权，`kernel.storage_admin` 仅供外壳使用，均未向外部插件开放。
- 插件停用、卸载或替换时必须释放定时器、叠加层、信号与后台任务，不遗留全局引用或线程。

## 语言服务与实时刷新

2.3.0 起，插件可用 `ctx.get_service("kernel.i18n", required=False)` 获取只读语言服务。契约见 [ILanguageService](../../bandscope/contracts/services.py)。未提供该服务的旧宿主可沿用插件原文。需要兼容旧宿主的代码应在导入 2.3.0 辅助类前检查能力。

| 调用 | 作用 |
| --- | --- |
| `service.current_language()` | 返回当前解析后的 `zh`、`en` 或 `de`。跟随系统时也返回具体语言。 |
| `service.publication_language()` | 返回新建出版图的默认语言。已有图的覆盖值和复现语言由导出流程处理。 |
| `service.tr(source, scope=ctx.plugin_id, **values)` | 以稳定键或中文源文案查找译文，替换具名参数。缺译先使用英语，再回退原文。 |
| `ctx.subscribe("shell.language_changed", handler)` | 接收 `language`、`previous` 和 `preference`。只在实际界面语言改变时发送。插件激活后先主动读取当前语言。 |

插件根目录下的 `i18n/zh.json`、`en.json`、`de.json` 是扁平字符串映射。清单继续提供 `name` 和 `description`。独立官方包通过 `plugin.name` 与 `plugin.description` 提供多语言元数据，构建目录时生成 `localized`，在签名验证后用于下载前展示。已安装但停用的插件可以从本地资源取得译名。

使用 [PluginText](../../bandscope/ui/plugin_text.py) 绑定按钮、标签和动作。每次激活创建一个实例，停用时调用 `close()`。复杂页面只更新原控件，保留选择、输入草稿、任务和计算结果。用 `itemData` 或动作 ID 判断行为。不要用译文作为参数值。示例见[插件开发指南](../../插件开发指南.md#让插件跟随界面语言)和 [EDC 瀑布图](../../plugins/edc_waterfall/entry.py)。

测试时从每种语言冷启动，在未保存步长时连续切换，再停用和重载。另用缺德语或没有词典的样例验证回退。运行 `python -m unittest tests.architecture.test_language_resources tests.ui.test_i18n tests.integration.test_language_switch tests.plugins.test_official_plugin_i18n`。新增界面文案应同步更新三语词典。可通过 `python -m scripts.diagnostics.language_inventory --out .local/outputs/language-inventory.json` 查找候选项，人工区分界面、协议和开发日志。按 [测试约定](testing.md) 隔离临时目录。

## 核心服务、扩展点与事件

### 核心服务

服务 ID 与 Protocol 定义在 `bandscope/contracts/services.py`（`IShellService` 在 `bandscope/contracts/ui.py`）。必需的 7 项（`REQUIRED_CORE_SERVICES`）：

| 服务 ID | 默认提供者（`product_manifest.json`） | Protocol 与职责摘要 |
|---|---|---|
| `core.shell` | `builtin.shell` | `IShellService`：槽位/区域贡献、`register_command` / `execute_command`、`show_toast`、主题、`open_settings`。 |
| `core.workspace` | `builtin.workspace` | `IWorkspaceService` 管理数据源、页面、视图、页面参数、层级与焦点。2.3.0 起视图按需扩容。`MAX_VIEWS = 6` 仅供旧插件兼容导入。 |
| `core.data` | `builtin.data` | `IDataService`：只读快照抓取 `capture_view_data`、轴列表、派生体登记。 |
| `core.compute` | `builtin.data` | `IComputeService`：后台任务 `submit_task`、后端与 CUDA 可用性查询。 |
| `core.canvas` | `builtin.canvas` | `ICanvasService`：叠加层 `acquire_overlay_layer`、2D/3D 坐标映射、射线拾取、工具仲裁、视图挂载与快照。 |
| `core.persistence` | `builtin.persistence` | `IPersistenceService`：Schema 8 配方读写、页面状态捕获/恢复、缺失插件占位页型。 |
| `core.export` | `builtin.export` | `IExportService`：按页型查询/执行导出；不支持的格式返回 `unsupported_format`。 |

可选核心服务 2 项（`OPTIONAL_CORE_SERVICES`）：`core.updates`（`builtin.updates`，`IUpdateService` 含 `fetch_official_catalog` 与 `download_official_package`）与 `core.agent`（`builtin.agent`）。所有核心服务都声明 `health_check()`。

外部插件可以在 `provides_services` 中声明 `core.*` 且 `role: "core_provider"` 来提供替代实现，但声明本身不会自动接管；切换核心提供者只能经设置页显式确认（`REPLACE_CORE_PROVIDER` 在任何授权档位都强制界面点击，内核 `bandscope.kernel.provider_policy` 持久化选择并处理崩溃回退与隔离）。

### 扩展点

`ctx.contribute(extension_point, item)` 使用 `bandscope/contracts/services.py` 的扩展点 ID：

| 扩展点 ID | 贡献项 | 说明 |
|---|---|---|
| `ui.slot` | `SlotContribution`（`bandscope/contracts/ui.py`） | 向槽位/锚点贡献控件或动作；`widget_factory` 与 `action_factory` 必须二选一。 |
| `ext.page_types` | `PageTypeProvider`（`bandscope/contracts/canvas.py`） | 可持久化的页面类型：参数、渲染模型、视图控制器、序列化与导出。 |
| `ext.canvas_tools` | `CanvasToolProvider` / `CanvasTool` | 2D/3D 原图交互工具；画布按 `exclusivity_group` 仲裁。 |
| `ext.exporters` | `ExporterProvider`（`bandscope/contracts/persistence.py`） | 导出格式提供者；`supported_formats` 之外返回 `unsupported_format`。 |
| `agent.tools` | `AgentToolContribution`（`bandscope/contracts/agent.py`） | 动态工具目录贡献；`handler` 与 `command_id` 二选一。 |
| `ext.volume_display_hooks` | `VolumeDisplayHook` | `hook_id` + `energy_opacity_multiplier(energy_values, display_range)`，只读显示倍率。 |
| `ext.shell_regions` | `RegionContribution` | 结构性区域：`region.left.pages`、`region.center.views`。 |
| `ext.settings_pages` | `SettingsPageSpec` | 设置窗口页面；`category` 为 `settings.categories` 下的锚点（如 `anchor:settings.plugins`）。 |
| `ext.canvas_test_surfaces` | `CanvasTestSurfaceProvider` | 离屏自测画布测试面（`builtin.canvas` 提供 2D/3D 实现）。 |
| `ext.source_transforms` | `SourceTransformProvider` | 源级共享变换（如去噪）；由数据服务抓取快照时应用。 |

#### 托管公共业务扩展点（`ctx.extensions`，自 2.0.6 起）

除上述 10 个经典扩展点外，随附业务插件与第三方插件平等使用 `ctx.extensions`（`define_point` / `register` / `list` / `resolve` / `subscribe`）发布与消费受控扩展点（不允许经旧 `contributions()` 取回原始回调）：

| 扩展点 ID | 定义插件 | 版本 | 职责 |
|---|---|---|---|
| `ext.denoise_methods` | `builtin.denoise` | `1.0` | 去噪管线步骤算法（内置 6 种 + 第三方；支持通用参数表单与自定义编辑器） |
| `ext.data_readers` | `builtin.data` | `1.0` | 数据文件探测、多数据集枚举与只读读取器（含 provenance 校验复现） |
| `ext.colormaps` | `builtin.display_controls` | `1.0` | 具名色带（序列化 LUT 采样表与 `under`/`over`/`bad` 特殊值规则，支持冻结回退快照） |
| `ext.path_samplers` | `builtin.slicing` | `1.0` | 路径切片采样器（接收只读体数据、反向/非均匀轴、单位、厚度与帧信息） |
| `ext.spectral_analyses` | `builtin.spectral_analysis` | `1.0` | 按页面语义、选区和维度发现的外部曲线/二维能谱分析（复用通用结果页与重算） |
| `ext.calibration_solvers` | `builtin.calibration` | `1.0` | 外部定标求解器（仅输出候选坐标、单位与依据，由宿主核对代次与轴长后确认提交） |

新增业务服务与错误码：
- `builtin.crop_selection.service`：公开按页选区快照、修订号校验、预览/提交分离事件（`builtin.crop_selection.preview_changed` / `builtin.crop_selection.committed`）与坐标换算。
- `builtin.local_enhancement.service`：公开局部增强区域快照、单区域/全局锁定、尊重锁定的批量更新回执与从选区显式创建。
- `kernel.extension_catalog`：所有插件与 Agent 只读查询实时扩展点定义、贡献者、版本、可用性与不可用原因。
- 新增 `ErrorCode`：`extension_point_not_found`、`contribution_not_found`、`contribution_conflict`、`version_incompatible`、`plugin_suspended`、`revision_conflict`、`missing_step_confirmation`。

#### 第三方相互扩展与双工程联测示例

```python
# 提供方插件（定义点 lab_fit:models）
ctx.extensions.define_point("lab_fit:models", version="1.0", description="拟合模型")
models = ctx.extensions.list("lab_fit:models", available_only=True)
handle = ctx.extensions.resolve("lab_fit:models", "lab_lines:lorentz")
result = handle.invoke(request, cancel=cancel, progress=progress)

# 贡献方插件（默认可选依赖，定义方未装时仅该贡献不可用，不阻断启动）
ctx.extensions.register(
    "lab_fit:models",
    "lab_lines:lorentz",
    handler,
    version="1.0",
    accepts=">=1,<2",
    display_name="洛伦兹线型",
)
```

开发工具支持四种最小扩展模板（`bandscope.kernel.projects.scaffold_extension_project`：`define_point`、`denoise_method`、`data_reader`、`exporter`），以及双工程隔离试用（`TrialManager.load_many`）与双工程离屏自测（`run_selftest(host_dir, companion_dirs=[contrib_dir])`，双方摘要与依赖版本共同绑定，任一工程改动立即作废旧通过状态）。

### 稳定槽位与锚点

`bandscope/contracts/ui.py` 定义 `SLOT_IDS`：`top_toolbar.left`、`top_toolbar.right`、`sidebar.right.cards`、`canvas.floating_toolbar`、`canvas.bottom_bar`、`canvas.context_menu`、`page_tree.context_menu`、`statusbar.left`、`statusbar.right`、`settings.categories`、`canvas.selection_toolbar`（框选工具的次级面板，由外壳承载，只在框选工具激活时出现）。各槽位的标准锚点见 `ANCHOR_IDS`（如 `anchor:card.denoise`、`anchor:ctx.analysis_submenu`、`anchor:settings.plugins`、`anchor:tb.agent`、`anchor:status.agent_pet`）。悬浮工具栏除原有工具锚点外还有 `anchor:tool.preset_3d`、`anchor:tool.reset`、`anchor:tool.axes`、`anchor:tool.flip`、`anchor:tool.focus`；框选次级面板的锚点是 `anchor:sel.edc`、`anchor:sel.slice_dos`、`anchor:sel.new_region`。`SUBMENU_TITLES` 把菜单锚点映射到子菜单标题（例如 `anchor:ctx.analysis_submenu` → 「处理分析」），宿主按锚点把动作收进同一个真实子菜单，该锚点没有可贡献动作时整个子菜单不创建。

- `AnchorSpec(relative_to, position)`：`position` 取 `before` / `after` / `inside_header` / `inside_footer`；`relative_to=None` 表示槽位末尾。
- `SlotContribution(item_id, slot_id, anchor=None, order=100.0, when=None, enabled_when=None, widget_factory=None, action_factory=None)`：同锚点按 `order` 升序、再按 `item_id` 稳定排序；`when` 为 `VisibilityPredicate`，不满足时整项隐藏；`enabled_when` 同构，不满足时保留但禁用（菜单项同样禁用）。
- `VisibilityPredicate(view_kinds=?, has_source=?, page_kinds=?, min_view_count=?, tool_ids=?, min_scan_frames=?, predicate=?)`：除视图类型、数据源与页型外，还可要求「至少 N 个视图」（如「专注画布」要求 2 个）、「这些工具之一处于激活状态」（框选次级面板）、「扫描轴至少 N 帧」（切片内强度积分要求 ≥2）。
- `WorkspaceContext` 除 `view_kind` / `page_kind` / `has_source` / `source_id` / `page_id` / `view_id` 外还提供 `view_count`、`page_params`、`active_tool_ids`、`scan_frames`、`return_3d_page_id`，供上述谓词与自定义 `predicate` 使用。
- `SettingsPageSpec(page_id, title, category, factory, order=100.0)`。插件管理页的条目级「设置」按钮按 `page_id` 以 `<plugin_id>:` 或 `<plugin_id>.` 开头匹配到对应插件（例如 `edc_waterfall:settings`）。
- `IShellService.register_command(command_id, title, handler, *, shortcut="", when=None)` 注册命令，`execute_command` 返回 `CommandReceipt(ok, code, message, result)`。

### 事件主题

`bandscope/contracts/services.py` 中的事件包括 `shell.theme_changed`、`shell.language_changed`、`workspace.source_changed`、`workspace.page_created`、`workspace.page_updated`、`workspace.page_deleted`、`workspace.view_opened`、`workspace.view_closed`、`workspace.focus_changed`、`canvas.volume_loaded`、`canvas.volume_transition`、`canvas.volume_migration`、`data.source_loaded`、`data.source_unloaded`、`kernel.plugin_deactivated`、`kernel.plugin_reloaded`、`kernel.plugin_activated`。插件用 `ctx.subscribe(topic, handler)` 监听，用 `ctx.publish(topic, payload)` 发布自有主题。

### 主要数据与结果契约

- 只读数据：`bandscope.contracts.data` 的 `DataSnapshot`（`scope`、`kind`、只读数组、`axes`、`source_id`、`data_generation`、可选 `scan`）、`AxisSpec`、`ScanAxisSpec`、`Curve`、`Map2D`、`Volume3D`、`Volume4D`。
- 计算：`bandscope.contracts.compute` 的 `TaskHandle`、`CancelToken`（`cancelled` / `cancel()` / `raise_if_cancelled()`）、`NumericBlock`、`ResourceBudget`；默认上限 `MAX_VOLUME_BYTES = 512 MiB`、`MAX_CURVE_POINTS = 200_000`、`MAX_CURVES_PER_GROUP = 12`、`MAX_MAP2D_CELLS = 4_000_000`。
- 画布：`bandscope.contracts.canvas` 的 `PointerEvent2D/3D`、`RaySegment3D`、`RayProfile3D`、`EventAction`、`CanvasTool`、`PageTypeProvider`、`PageViewController`，以及声明式叠加层原语 `Point2D`、`Handle2D`、`Polyline2D`、`Polygon2D`、`Rect2D`、`Line2D`、`Text2D`、`CurveOverlay2D`、`ImageOverlay2D`、`Point3D`、`Handle3D`、`Polyline3D`、`Box3D`、`Plane3D`、`Label3D`、`ParticleCloud3D`。
- 持久化与导出：`bandscope.contracts.persistence` 的 `RECIPE_SCHEMA_VERSION = 8`、`PageStateEnvelope`、`RecipeSchema8`、`MissingPluginPlaceholder`、`ExporterProvider`、`ExportPayload`、`ExportReceipt`。未注册的 `page_kind` 由 `builtin.persistence` 接管为只读占位页，原始 `payload` / `display_state` / `provenance` 逐字节保留并无损写回，对该页导出返回 `plugin_provider_missing`。
- Agent：`bandscope.contracts.agent` 的 `AuthorizationClass`、`AuthorizationLevel`、`AUTHORIZATION_MATRIX`、`AgentToolContribution`、`SelfTestReport`、`TestHarnessDriver`。
- 错误码：所有回执与异常使用 `bandscope.contracts.errors.ErrorCode`（如 `legacy_api_unsupported`、`manifest_invalid`、`reserved_plugin_id`、`signature_invalid`、`stale_instance`、`invalid_params`、`unsupported_format`、`plugin_provider_missing`、`selftest_failed`、`ok`）。

## 普通插件的八类能力

下表的版本指需要依赖所列行为时建议声明的最低宿主版本。旧的托管扩展点自 2.0.6 提供，点本身沿用 1.0。依赖本轮完整流程、范围限制或数据校验的消费方也应要求 2.3.0。未验证的旧环境请按功能探测，不依据版本号假定提供者已启用。以下入口均通过 `ctx` 调用。AI 列还须满足前述连接、来源和用户授权。

| 责任方和最低版本 | 输入、公开入口与返回 | 副作用和 AI 条件 | 正例与拒绝对照 |
|---|---|---|---|
| 数据与读取器 · data，2.3.0 | `core.data.probe_file`、`list_datasets`、`load_datasets`，按路径、读取器、数据集和参数返回逐组结果。用 `source_provenance` 取来源 | 加载登记成功组。读取器不自动成为 AI 工具 | [多组读取](../../tests/integration/test_data_export_reader.py)涵盖部分失败、选择和取消。[配方](../../tests/integration/test_stage4a_extensibility.py)对照同文件不同增益 |
| 工作区与选区 · workspace、crop_selection，2.3.0 | `core.workspace.get_page` 和 `describe_page_semantics` 按页 ID 查目标。由 `builtin.crop_selection.service.get_selection_snapshot` 取选区修订 | 改参传 `expected_params_revision`，改框传 `expected_revision`。助手只用获准的动作 | [显式目标](../../tests/integration/test_a_targets_public.py)对照失效父页、后台框、旧修订和一次提交事件 |
| 计算与预处理 · data、denoise，2.3.0 | `core.compute.active_backend` 查询后端。`submit_task` 返回任务句柄，使用 `progress`、`cancel`、`result`。原源快照可 `blocks(axis, size, overlap)` | 使用自身插件 ID 登记任务。任务本身不获得写页权限，继承发起者限制 | [预算和资源](../../tests/builtin/test_data_compute_lifecycle.py)、[任务参与者](../../tests/integration/test_compute_participants.py)对照取消、热换和过期结果 |
| 科研扩展 · 对应业务提供者，2.0.6，完整流程 2.3.0 | `ctx.extensions.register/list/resolve` 接读取器、同形去噪、色带、路径采样、能谱与定标。通过有效句柄调用 | 计算或产生候选。助手需同时获准使用通用动作和选中的贡献 | [色带、去噪](../../tests/integration/test_stage4b_extensibility.py)、[能谱、路径、定标](../../tests/integration/test_stage4c_extensibility.py)检查参数和失效 |
| 页面与交互 · canvas，2.3.0 | `ext.page_types`、`ext.canvas_tools`、`core.canvas.viewport_snapshot`、坐标换算、射线、覆盖层和时间绑定 | 仅改变所属视图。控件转发同样按动作限权 | [倍率与通知](../../tests/builtin/test_canvas_curve_zoom_runtime.py)检查只读、复位、切焦和卸载。[三维几何](../../tests/builtin/test_canvas_3d_geometry.py)核对口径和掩膜 |
| 结果与复现 · workspace、data、spectral_analysis、export、persistence，2.3.0 | `core.workspace.create_page` 建曲线、曲线组或图页。用 `core.data.register_derived_volume` 将派生体登记为独立数据源。`core.export.describe_formats/pre_export_summary/export_page` 写出。`core.persistence.save_recipe/load_recipe` 恢复 | 建页、登记源、写文件和重开均需对应授权。导出要检查目标文件 | [结果与双源](../../tests/integration/test_c_results_curves.py)、[页面导出](../../tests/integration/test_stage4d_export_persistence_updates_agent.py)覆盖网格和单位不符、缺测与错源 |
| 协作与生命周期 · kernel，2.0.6，参与任务校验 2.3.0 | `define_point` 定义有命名空间的点，用 `list(..., available_only=False)` 读取不可用原因。版本相容时解析句柄 | 注册随实例撤销。协作不会增加 AI 调用范围 | [双包](../../tests/integration/test_a_composition.py)核对两方互相消费，任一方停用后独立入口仍可用 |
| 动作与 AI · shell、agent、kernel，2.3.0 | `core.shell.register_command/execute_command` 与 `agent.tools` 共用业务回执 | 读写按具体操作判定。默认手动，受限动作不可用别名重放 | [旧包](../../tests/integration/test_action_access_migration.py)、[四入口](../../tests/integration/test_action_access_cross_entry.py)对照未授权、撤销、嵌套与缓存 |

### 快照和目标

读整源原始强度时，用 `capture_view_data(page_id=pid, scope="source_raw", include_source_transforms=False)`。只需要当前页面的数值或显示结果时，分别用 `page_raw` 或 `displayed_current`。派生页没有可解析的载荷会明确失败。整源请求不能借用其他页面的来源。原图与结果页同形也要分别核对数值、坐标、单位和元数据。重开配方后使用重映射的父页 ID。

`array_axis_order` 按数组维列出坐标轴下标。二维图的轴为横、纵，图像通常按行、列存储，对应 `(1, 0)`。源切片可为 `(0, 1)`，不能从方阵的形状推断。有效掩膜以 True 表示可用点，与数值同序。三维射线采样当前只支持 `displayed_current`，原始口径不可用时拒绝。后台写入前按原来源、页面参数修订、选区修订和贡献句柄逐项复查。只切换焦点不会把结果转交给其他页面。

### 能谱分析与重算

在 `ext.spectral_analyses` 登记一次。输入为 [SpectralAnalysisRequest](../../bandscope/contracts/data.py)，按属性读 `snapshot`、`selection`、`params`。在贡献 metadata 里声明 `required_data_kinds`、`required_axes`、`required_units`、`requires_selection`、`schema` 和 `result_kind`。参数采用 `ParameterSchema`。曲线返回一维 `x/y` 和标签、单位。二维结果以 `x/y` 为坐标，`data` 按横、纵排列，另附 `value_label/value_unit`。详见[完整作者和消费方示例](../../tests/integration/test_c_spectral_public.py)。

普通插件用 `ctx.get_service("core.shell").execute_command(...)`。下列后缀的命令前缀是 `builtin.spectral_analysis:`，绑定的工具前缀是 `builtin.spectral_analysis.`。画布右键菜单也由同一个提供者执行。

1. 用 `discover_external_analyses(page_id=pid)` 读可见算法、版本、参数、当前适用条件和不可用原因。
2. 用 `run_external_analysis(analysis_id=aid, page_id=pid, params=values)` 提交，可指定 `open_view` 和 `activate`。检查外层 `ok` 和内层 `result`。受理后保存 `task_id`。
3. 从同一发起会话用 `get_analysis_task(task_id=tid)` 查询，或用 `cancel_analysis_task` 取消。只有 `succeeded` 且能读回对应的结果页才表明成功。`failed`、`cancelled` 和不可访问须分别处理。任务历史只保存最近 128 项轻量回执。
4. 调用 `recompute_external_analysis(result_page_id=rid, params_override=values, mode="original")` 重现原选区和处理条件。原输入、版本或坐标不可用时拒绝。`mode="current"` 采用当前条件并更新来源记录。两种方式均执行与首次相同的参数及输出校验。

独立使用计算服务时，`params["__involved_plugins__"]=(handle,)` 可绑定同一个实例句柄。无源页面须在 `inputs["snapshot"]` 传无来源且代次为 0 的匹配快照，并在 `params["__sourceless_page_id__"]` 指定其页面。释放调用方的句柄后，大数组可回收。曲线缺测可用 NaN 或 JSON null 保留空位。曲线组用 `x_match_policy="per_curve"` 保存各自横轴，通过 `builtin.spectral_analysis.curve_pages` 服务的 `read_curve_axes` 读回。不同网格不共用一列横坐标。

### 定标预览与确认

在 `ext.calibration_solvers` 登记求解器。收到的映射包含来源、页面、数据代次、只读轴、单位和参数。返回 `axes` 中的 X、Y、E 候选，可附 `units` 和 `evidence`。下列命令与工具均以 `builtin.calibration:` 开头。

- `list_calibration_solvers` 返回可见求解器。`preview_calibration` 用 `solver_id`、目标和 `params` 创建候选，返回 `candidate_id`、影响页面及轴变化。只预览不写入。助手除列表外须显式传入 `source_id` 或 `page_id`。
- 同一发起方可用 `cancel_calibration` 放弃，或用 `request_calibration_commit` 请求宿主向用户确认。两者均传候选编号。调用方不能传入 `confirmed` 或代替用户批准。遇到 `pending_confirmation` 仍未提交。请核对 `committed` 和实际坐标。
- 每个实例最多保留 32 个未决候选。助手按会话、MCP 按连接区分发起方，本地手动调用共享 `manual` 身份。取消、过期、重复、换实例、换发起方或撤权均不能写入。批准后数据服务仅在原源提交一次，选区也仅重映射一次。[定标委托测试](../../tests/integration/test_calibration_delegation.py)覆盖单轴、全轴和切焦。

### 自绘页接入倍率工具

控制器可按需实现 [四个可选协议](../../bandscope/contracts/canvas.py)。`curve_zoom_snapshot` 回报可用性、请求倍率、有效倍率和当前范围。`set_curve_zoom_ratio(x, y)` 后由宿主回读。`reset_curve_zoom` 恢复基线，设定值可以保留。`set_curve_zoom_listener` 接收首帧、清空与变化通知，用 None 解绑。缺少写入或复位时对应按钮禁用。各视图独立，控制器仍能处理自己的滚轮。普通插件没有因此获得控制其他页面倍率的服务方法。

## 按能力开发（4 个官方插件示例）

### 1. 显示钩子与侧栏卡片（`flat_band_opacity`）

`plugins/flat_band_opacity/entry.py` 在 `activate(ctx)` 中获取可选服务并贡献卡片与显示钩子：

```python
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE,
    EXT_UI_SLOTS, EXT_VOLUME_DISPLAY_HOOKS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

class FlatBandOpacityPlugin(BandScopePlugin):
    def activate(self, ctx: PluginContext) -> None:
        runtime = FlatBandRuntime(
            ctx,
            shell=ctx.get_service(CORE_SHELL, required=False),
            workspace=ctx.get_service(CORE_WORKSPACE, required=False),
            canvas=ctx.get_service(CORE_CANVAS, required=False),
            data=ctx.get_service(CORE_DATA, required=False),
        )
        ctx.contribute(EXT_VOLUME_DISPLAY_HOOKS, EnergyOpacityHook(runtime, ctx.plugin_id))
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="flat_band_opacity:card",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=20.0,
                when=VisibilityPredicate(view_kinds=("3d",)),
                widget_factory=create_flat_band_card,
            ),
        )
```

- `EnergyOpacityHook.energy_opacity_multiplier(energy_values, display_range)` 返回与能量轴等长的只读倍率数组（无有效条目时返回全 1）；宿主只把它乘进体渲染显示通道，不改原始强度、颜色映射、色条与导出数值。
- 逐页参数经 `core.workspace.update_page_params(page_id, {"flat_band_opacity": state}, recompute=False)` 写回，随后调用 `core.canvas.refresh_view(view_id)`；插件级设置经 `ctx.settings_store()` 持久化。
- 命令通过 `shell.register_command` 注册（`flat_band_opacity:set_state`、`flat_band_opacity:clear`），同时贡献 `agent.tools` 工具；订阅 `kernel.plugin_activated` / `kernel.plugin_reloaded` 在外壳服务变化后重新注册命令。

### 2. 二维分析任务与结果页（`integral_demo`）

`plugins/integral_demo/entry.py` 演示最小分析链路：

- 经 `ui.slot` 贡献 `sidebar.right.cards` 卡片，`when=VisibilityPredicate(view_kinds=("2d",))`。
- 优先调用 `core.canvas.capture_view_snapshot(view_id)` 取得当前显示快照。未渲染时回退 `core.data.capture_view_data(view_id=..., page_id=..., scope="displayed_current")`。二维快照 `kind is DataKind.MAP_2D`，`axes=(x_axis, y_axis)`。按 `metadata["array_axis_order"]` 将数组和掩膜的维度映射到轴。`(1, 0)` 对应 `(ny, nx)`，`(0, 1)` 对应 `(nx, ny)`。旧快照沿用示例中的源切片和 `image_order` 判断。
- 在 `core.compute.submit_task` 提交后台积分，传入取消令牌与进度回调；任务完成时核对来源 `data_generation` 未过期，丢弃过期/取消的迟到结果。
- 通过 `core.workspace.create_page("builtin:generic_curve", source_id=..., parent_page_id=..., params=..., open_view=False, activate=False)` 登记一维曲线结果页，绝不抢焦点；参数包含来源、积分轴与数值元数据。
- 注册 `integral_demo:analyze` / `integral_demo:cancel` 命令与同名 `agent.tools` 工具，订阅内核激活/重载事件补注册命令。

### 3. 自定义页型、上下文菜单与设置页（`edc_waterfall`）

`plugins/edc_waterfall/entry.py` 展示派生页与设置页接入：

```python
class EdcWaterfallPlugin(BandScopePlugin):
    def activate(self, ctx: PluginContext) -> None:
        runtime = EdcWaterfallRuntime(ctx, ...)
        provider = WaterfallPageProvider()
        ctx.contribute(EXT_PAGE_TYPES, provider)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="edc_waterfall:create_action",
                slot_id="canvas.context_menu",
                anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
                order=20.0,
                when=VisibilityPredicate(has_source=True),
                action_factory=edc_waterfall_action_factory,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="edc_waterfall:settings",
                title="EDC 瀑布图",
                category="anchor:settings.plugins",
                factory=create_edc_waterfall_settings_page,
                order=30.0,
            ),
        )
```

- 页型 `WaterfallPageProvider` 声明 `page_kind = "edc_waterfall:waterfall"`、`display_name = "EDC 瀑布图"`、`requires_source = False`、`can_duplicate = True`、`surface_kind = "custom_widget"`、`export_formats = ("npz", "json")`，实现 `create_initial_params`、`compute_render_model`、`create_view_controller`、`serialize_page` / `deserialize_page`、`export_payload`。
- 页面参数自包含（`k` / `energy` / `raw_curves` / `curves` / 标题与来源），`serialize_page` / `deserialize_page` 供配方 Schema 8 无损往返；页内「切换偏移」按钮经 `core.workspace.update_page_params(page_id, {"offset_step": ...}, recompute=True)` 写回参数并重绘。
- 导出只声明 `npz` / `json`；其他格式由 `core.export` 返回 `unsupported_format`。插件停用或卸载后 `builtin.persistence` 的只读占位页型接管该页，导出返回 `plugin_provider_missing`，再次保存配方时原始字段逐字节保留；重新装回插件后真实页型自动恢复接管。
- 设置页由 `ext.settings_pages` 贡献；在「设置 → 应用管理 → 插件管理」的「已安装」列表点该插件的「设置」按钮会打开其设置页。插件设置写入 `ctx.settings_store()`。

#### 自定义页工具通道（`PageViewController` 可选钩子）

`surface_kind == "custom_widget"` 的页面默认可独立工作；若控制器额外实现以下可选钩子（画布服务按 `hasattr` 逐个探测，未实现时该页行为与之前完全一致），就能像内置渲染面一样接收声明式叠加层、指针事件与工具命中：

- **叠加层绘制**：`set_overlay_items(items) -> None`。服务把该视图当前所有图层的 `OverlaySpec2D` 按图层 `z_order` 与插入顺序聚合成元组传入；图层增删改、插件停用摘除叠加层时都会调用，传空元组即清空；视图关闭时画布服务调用控制器的 `dispose()`，实现方在 `dispose()` 里清理自己的画布。实现方只需重绘自己的画布（内置 1D/2D 渲染面与多曲线页的 `CurvesViewController` 支持 `Line2D`、`Handle2D`、`Point2D`、`Polyline2D`、`Polygon2D`、`Rect2D`、`Text2D`、`CurveOverlay2D`、`ImageOverlay2D`）。
- **视口与数据坐标互转**：`map_viewport_to_data(vx, vy) -> Optional[Tuple[float, float]]`、`map_data_to_viewport(x, y) -> Optional[Tuple[float, float]]`。坐标口径与 `PointerEvent2D.viewport_xy` 相同（相对控制器绘图控件的逻辑像素，原点左上、y 向下）；视口不在坐标轴内时前者返回 `None`。可选补充 `pixel_tolerance_data(vx, vy)`（0.5 逻辑像素对应的数据容差，缺省 `(0.0, 0.0)`）与 `map_viewport_to_data_unconstrained(vx, vy)`（轴外仍返回数据坐标，用于拖拽手柄移出坐标轴）。服务级 `core.canvas.map_2d_viewport_to_data` / `map_2d_data_to_viewport` 在这些钩子存在时同样支持自定义页。
- **指针转发与 Esc**：`set_pointer_sink(dispatch, escape) -> None`。画布服务在挂载视图后注入两个回调：控制器在自身控件收到鼠标按下/双击/移动/松开/滚轮时调用 `dispatch(phase, button, modifiers, viewport_xy, wheel_delta=0.0) -> EventAction`，服务负责映射数据坐标、用 `map_data_to_viewport` 与 `hit_radius_px` 判定 `hit_overlay_id` / `hit_handle_id`（与 `BuiltinSurface2D` 语义一致）、路由给当前活动工具并把工具返回的 `EventAction` 回传给控制器（`CONSUME` 时控制器可消费原始 Qt 事件）；收到 Esc 时调用 `escape() -> bool`，由服务执行「先关工具浮窗/交给工具 Esc 处理器，再停用工具」两级退出并返回是否已消费。
- 工具侧无需感知自定义页：`CanvasTool.on_pointer_event` 仍只接收标准 `PointerEvent2D`；工具互斥、叠加层归属、视图关闭/失焦/插件停用时的强制取消与叠加层摘除沿用画布服务现有路径。未实现上述钩子的自定义页不接收返回的叠加层、不参与命中判定，`core.canvas` 映射返回 `None`。

```python
class MyPageController:
    def widget(self):            # 必选：PageViewController 协议
        ...
    def export_view_state(self):
        ...
    def restore_view_state(self, state):
        ...
    def dispose(self):
        ...                      # 释放自己的 artist / 定时器 / 事件过滤器

    # 可选：自定义页工具通道（全部按 hasattr 探测，可只实现需要的部分）
    def set_overlay_items(self, items):
        self._items = tuple(items)   # 空元组表示清空，随后重绘自身画布

    def map_viewport_to_data(self, vx, vy):
        return self._to_data(vx, vy)  # 轴外返回 None

    def map_data_to_viewport(self, x, y):
        return self._to_viewport(x, y)

    def set_pointer_sink(self, dispatch, escape):
        self._dispatch, self._escape = dispatch, escape
```

#### 自定义页型接入画布底栏时间轴（可选协议 `interval_binding`）

画布底栏的时间轴控件对 `2d` / `3d` / `1d` / `custom` 四类页面视图都会创建；是否显示由页型提供者决定。`ext.page_types` 贡献项可以额外实现下面的可选协议（契约外扩展，定义在 `bandscope/core/interval_binding.py`，不改 `bandscope/contracts/**`）：

```python
from bandscope.core.axis_interval import AxisInterval, AxisSpace
from bandscope.core.interval_binding import INTERVAL_KIND_TIME, IntervalBinding


class MyPageProvider:
    page_kind = "my_plugin:result"
    surface_kind = "custom_widget"      # 或 "2d" / "1d"

    def interval_binding(self, page, axes, *, kind):
        """kind 取 "time"（时间轴 / 扫描轴）或 "axis"（当前页空间轴）；返回 None 表示该页不用这条底栏。"""
        if kind != INTERVAL_KIND_TIME:
            return None
        spec = next((axis for axis in axes if str(getattr(axis, "role", "")) == "T"), None)
        if spec is None:
            return None
        space = AxisSpace(
            "delay", spec.values, label=spec.label or "时间", unit=spec.unit, source="file"
        )
        params = page.provenance["params"]
        raw = params.get("time_interval")
        interval = (
            AxisInterval.from_dict(dict(raw), default_axis_key="delay")
            if isinstance(raw, dict)
            else None
        )
        if interval is None:
            interval = space.as_interval(low=space.minimum, up=space.minimum, locked=True)
        interval.set_bounds(space.minimum, space.maximum)

        def write(new_interval):
            return {"time_interval": new_interval.as_dict()}

        return IntervalBinding(kind, space, interval, True, write)
```

要点：

- 前提：页面要带 `source_id`，宿主用 `core.data.list_axes(source_id)` 取轴，并需要其中 `role == "T"` 的轴规格；没有来源或没有扫描轴时返回 `None` 即可。
- `editable=False` 或返回 `None` 时底栏整条隐藏（没有只读展示态），所以只带冻结快照、不能按时间重算的页不要声明可编辑绑定。
- 写回通路唯一：宿主把 `write()` 返回的 params 交给 `core.workspace.update_page_params(page_id, params, recompute=...)`——拖动预览 `recompute=False`，松手提交 `recompute=True`；随后在 `compute_render_model` 里按新参数重算即可。
- 冻结快照通用页（`builtin:generic_map2d` / `builtin:generic_curve` / `builtin:generic_curves`）只携带结果快照、没有重算通路，不显示时间轴；需要时间轴控制的结果页请自建页型。官方插件 `edc_waterfall` 目前未实现该协议，瀑布页因此没有时间轴。
- 接受助手实测曲线组的页型可在提供者上声明 `accepts_measured_series = True`。助手的 `list_page_types` 会列出此能力。创建页时宿主先核验同一来源页上的测量编号、会话、修订和数据代次，再把 `params.curves.series` 中的引用展开为曲线坐标和值，并记录 `measured_series` 来源。提供者仍需在 `create_initial_params` 校验曲线快照。未声明此能力的页型不能接收测量引用，原有手填坐标的使用方式不变。

#### 切片和二阶导的独立重算

随附插件通过 `ext.page_types` 获取页型提供者。以下方法是切片与能谱分析插件之间的可选接口，其他页型无需实现。

- `freeze_volume_params(page)` 返回可序列化的三维处理参数，包括来源、方向、阈值和有效时间。切片把这份记录保存在 `source_3d.volume_recipe` 中，路径页继承到 `path_source.volume_recipe`。记录不包含体数组。
- `compute_frozen_volume(consumer, data, recipe, settings)` 使用消费页锁定的去噪链和本次时间区间，返回三维 `DataSnapshot`。恢复失败时显式报错，防止下游误用原始强度。
- `compute_analysis_snapshot(page, data, cancel=None)` 使用传入的切片参数生成二维快照。调用方提供消费页 ID 和冻结的来源参数，在返回后应用该级锁定的去噪。该接口不更新父页控件或视图。路径快照的轴顺序为 K、E，图像数组形状为 `(len(E), len(K))`。

### 4. 声明式叠加层与体数据事件（`voxel_swarm_intro`）

`plugins/voxel_swarm_intro/entry.py` 只消费事件、提交纯数据粒子帧：

- 订阅 `canvas.volume_loaded`（首次渲染体数据，`kind=intro`）、`canvas.volume_transition`（裁剪/裁空/切回后的体素差集，`kind=exit` / `enter`）与 `canvas.volume_migration`（多视图迁移，`kind=migrate_out` / `migrate_in`）。
- 通过 `core.canvas.acquire_overlay_layer(view_id, layer_id, z_order=80)` 获取声明式叠加层（不传 `owner_plugin_id`，归属由调用方上下文决定），每帧提交 `ParticleCloud3D`（如 `positions`、`landing`、`scalars`、`alpha`、`style`）。
- 事件载荷包含 `view_id`、`source_token`、`kind`、`targets`、`weights`、`shape`、`spacing`、`origin`，迁移事件可带 `flow_direction`、`flow_distance`、`flow_phase`；缺少目标体素或形状不匹配时记录告警并忽略该事件，不抛异常。
- 参数为插件级设置，经 `ext.settings_pages` 贡献设置页并写入 `ctx.settings_store()`；注册 `voxel_swarm_intro:set_params` / `voxel_swarm_intro:clear_overlays` 命令与 `agent.tools` 工具；停用或热重载时停止定时器并释放全部叠加层句柄，不遗留幽灵叠加层。
- 叠加层只影响显示，不改原始强度、颜色映射、色条或导出数值；伪影、坐标和主题由宿主与画布服务管理。

### 5. 导出器、画布工具与 Agent 工具

数组参数按维声明 `items`。有缺测的数值样本可声明为 `{"type":["number","null"]}`。只声明 `number` 时，传入 `null` 会被拒绝。未指定元素类型的数组仍须满足宿主对 JSON 深度、长度和有限值的约束。

后台生成页面时可选择 `open_view=False, activate=False`。请根据回执的 `page_registered`、`view_opened` 判断是哪一步完成。资源不足时已登记页面可以直接按 `page_id` 重开。若希望复制前先核对显示资源，使用 `duplicate_page(..., fail_on_view_limit=True)`。

- **导出器**（`ext.exporters`）：实现 `ExporterProvider` 的 `exporter_id`、`display_name`、`supported_formats` 与 `export(page, format_id, data, target_path, *, overwrite=False) -> ExportReceipt`。目标由 `ExportPayload` 描述；不支持格式返回 `unsupported_format`，不得静默降级。
- **画布工具**（`ext.canvas_tools`）：贡献 `CanvasToolProvider(tool_id, title, tool, anchor_id)`；`CanvasTool` 实现 `on_activate(view_id)`、`on_deactivate(view_id, reason="preempted")`（`reason` 取值含 `preempted`、`esc`、`view_closed`、`page_switched`、`plugin_unloaded`、`rotation_preview`）、`on_pointer_event(event) -> EventAction`；工具只读输入并通过叠加层/页面参数表达交互，不直接改原始强度。
- **Agent 工具**（`agent.tools`）：贡献 `AgentToolContribution(tool_id, title, description_plain, handler 或 command_id, parameters_schema, unit_constraints, applicable_page_kinds, op_class, examples)`；`handler` 与 `command_id` 必须且只能提供一个，`tool_id` 建议使用 `<plugin_id>:<action>`（官方示例：`flat_band_opacity:set_state`、`integral_demo:analyze`、`edc_waterfall:create`、`voxel_swarm_intro:set_params`）。工具目录、离线契约参考与 MCP 列表都由实时注册表动态生成。
- **Agent 交互与命令**：需要用户从界面触发的能力通过 `core.shell.register_command` 注册命令，再把工具指向该 `command_id`；用户安装、导出与选择外部文件夹仍只由界面点击触发。

### Agent 的动态动作和批量框选

分析对话通过 `list_plugin_actions` 查看实时插件动作，`describe_plugin_action` 也能查询内置工具。插件停用后应重新查询。调用 `run_plugin_action` 时传入 `tool_id`、`params` 和 `request_id`。运行时按目标动作校验参数、数据源和授权。嵌套对象有固定字段时声明 `properties`，开放对象只允许有大小和深度限制的 JSON。通过外壳命令执行时还要检查内层回执的 `ok`。

- 测量使用 `measure(operation="peaks")`。默认按框的并集沿指定轴投影。传入 `grouped=true` 可在 `measured.groups` 获取逐框、逐层的峰表，每次最多 64 组。`box` 从 1 开始，`layer` 使用原网格层号，未指定层时对整个窗口投影。`position_id` 仅在同次测量中标识完全相同的投影索引。`min_distance` 是组内峰位在投影网格上的最小欧氏距离，按极值优先，每组最多返回 12 个峰。
- `boxes` 输入网格索引，`roi_axes` 指定轴序，`coordinate_ranges` 返回实际采样范围的轴坐标。用相邻切片和局部谱线复核候选，只有索引的轴不推断物理单位。
- `builtin.crop_selection:add_selection` 保留默认框和单个 `bounds` 入口。批量时把 `view_id`、`page_id`、`revision` 和 `batch_bounds` 一并放入 `params`。每批 1–16 个框，按页面轴坐标传入 `[xmin,xmax,ymin,ymax]`，三维可追加 `emin,emax`。缺省 E 范围覆盖当前完整 E 轴。批量操作一次提交，失败只撤销本批新增项。用 `builtin.crop_selection:list_selections` 核对编号与范围。
- 在同一运行时和会话内，包装入口对已成功的非只读动作按请求编号和参数复用回执。不同参数复用同一成功编号会返回 `request_conflict`。重启后或结果不明时先回读状态，不能盲目重发。直接调用外壳命令不经过该缓存。

## 插件工程、试用与双自测

可信源码（手写或 Agent 制作）与随附插件走同一套 2.0 清单、协议与自测规则。源码在 BandScope 进程内执行，拥有当前用户权限；首次加载与重载都按 `bandscope.kernel.policy` 的统一三档授权裁决。

新工程在插件卡上显示正在试用的版本以及待验证的修改。设置中的「从文件夹导入」先复制到管理器的制作目录。选中作品，点击「交给助手」并确认，宿主核对所选副本的内容摘要后再复制。相同 ID 和相同内容可直接复用，同 ID 不同内容会拒绝覆盖。

### 工程与修订

- `bandscope.kernel.projects.ProjectStore` 管理可编辑插件工程：默认根由 `default_project_root()` 给出（`%LOCALAPPDATA%\BandScope\plugin-projects`，可用环境变量 `BANDSCOPE_PROJECT_ROOT` 覆盖）；运行中的内核 `PluginManager` 把工程放在 `<data_root>/projects`，`builtin.agent` 制作模式放在其插件数据目录 `projects/` 下。
- 每次成功创建、导入、写入、删除或恢复在 `.revisions/<plugin_id>/<编号>/` 留下完整快照（最多 50 份），`.index.json` 记录修订与元数据。写入前核对基线摘要，外部改动或并发编辑返回差异而不覆盖。
- 清单与静态检查不导入 Python：`check_project_directory` 校验清单、入口、路径、语法、链接、大小、依赖与宿主兼容，并在单次 AST 扫描中输出结构化 `diagnostics[]`（`rule_id`、`severity`、`path`、`line`、`column`（1 起字符列）、`message`、`suggestion`）。除原有旧接口、进程退出与全局钩子检查外，新增：`private_import`（错误：拦截直接/别名/拆分导入 `bandscope.app`、`bandscope.builtin`、`bandscope.kernel`、`bandscope.rendering.render_core` 或其他插件 `plugins.<id>`，允许 `bandscope.contracts.*`、`bandscope.ui` 与合法包内相对导入）、`blocking_activate`（警告：入口 `activate()` 内直接同步调用 `time.sleep`、`subprocess.run/check_call/check_output`、`urllib.request.urlopen` 或 `QThread.*sleep`）与 `unguarded_slot`（警告：`@pyqtSlot` 或同类信号直连槽中未受匹配异常处理的 `raise`、`open`、`json.loads`/`json.load`，仅 `finally` 不算捕获）。目录最多 512 个文件、共 64 MiB，不支持符号链接与联接点，忽略 `.git`、`__pycache__` 与字节码。
- 制作模式可经「插件管理」上方「从文件夹导入」复制已有工程，或使用 Agent 的 `list_projects` / `find_project` / `search_project_files` / `read_project_file`（支持 `start_line` / `end_line` 分段读取）/ `edit_project_file` / `write_project_file` / `delete_project_file` / `diff_project` / `check_project` / `test_project` / `test_plugin_interaction` / `load_project` / `reload_project` / `rollback_project` 工具。大文件局部修复优先走搜索 → 分段读取 → `edit_project_file`（基于整文件 SHA-256 基线、原子替换并留存单个可恢复修订）→ 回读 → 静态检查；外部 MCP 不暴露新增搜索与局部编辑能力。

### 窗口内试用

- `bandscope.kernel.trial.TrialManager` 只在当前窗口生效，不写正式安装登记表；试用工作副本位于 `<data_root>/trials`，每个插件 ID 同时只挂一个实例。
- 与已安装插件同 ID 时，试用临时替换当前窗口运行实例并保留正式安装记录；结束试用或关闭主窗口后恢复原安装版本。每次成功加载保留上一份已确认内容副本，新版本加载失败自动恢复上一版；恢复也失败则如实显示未运行并允许重试。
- 试用、重载与结束都走同一套实例替换约定：旧实例停止接收请求、释放追踪句柄、关闭设置页与叠加层；新实例 `activate()` 后内核调用 `restore_state()` 恢复可序列化状态。

### 双自测（`selftest.numeric` / `selftest.interaction`）

清单可选声明 `selftest.numeric`（`tests/selftest.json`）与 `selftest.interaction`（`tests/ui_selftest.py`）；这两条路径是打包白名单中 `tests/` 下唯一允许的文件。`bandscope.kernel.selftest_runner.run_selftest(project_dir, ...)` 统一执行：

1. **静态检查**由 `projects.check_project_directory` 完成，失败不运行后续测试。交付包应把数值实现置于插件根目录，并在 `tests/selftest.json` 中明确指定 `"entry": "numeric_selftest.py"`。源码自测的旧默认路径 `tests/selftest.py` 不在包内允许列表，入口缺失时无法打包。
2. **数值自测**：解析 `tests/selftest.json`（schema 1：`entry` 默认 `tests/selftest.py`、`function` 默认 `run`、`timeout` 1–30 秒默认 20、`tests` 含 1–16 个互异名称用例；每个用例含 `name`、`inputs`、`params`、`expected` 与可选 `rtol`/`atol`，默认 `1e-6`/`1e-9`）。子进程只加载工程临时副本，`run(inputs, params)` 返回与 `expected` 同名键的 float64 数值数组：字段集合与形状必须一致、拒绝无穷、与期望 `allclose(..., equal_nan=True)`。
3. **离屏交互自测**：`tests/ui_selftest.py` 提供 `run(driver)`，`driver` 实现 `bandscope.contracts.agent.TestHarnessDriver`：`load_synthetic_data("2d" | "3d" | "4d_scan")`、`find_slot_widgets(slot_id, anchor_id=?)`、`click_widget(name_or_text)`、`set_control_value(object_name, value)`、`dispatch_2d_pointer(...)`、`dispatch_3d_pointer(...)`、`workspace()`、`overlays(view_id)`、`trigger_hot_reload()`、`unload_plugin()`。

两个子进程都由 `bandscope.kernel._selftest_child` 在 `QT_QPA_PLATFORM=offscreen` 下运行，使用工程临时副本与临时设置/插件目录，施加 Windows Job Object 限额（默认总超时 45 秒、内存 2048 MB、最多 4 个进程），不读取用户真实设置、实验文件或已安装插件。2D 画布使用真实 `BandScopeFigureCanvas`（Agg），3D 画布使用 `OffscreenCanvas3DTestSurface`（纯数学射线/包围盒投影 + 声明式叠加层状态机，禁止在 offscreen 平台嵌入原生 Win32 QVTK 窗口）。

报告为 `SelfTestReport`（`project_id`、`content_sha256`、`numeric_passed`、`interaction_passed`、`static_check_passed`、`details`、`duration_seconds`）。`content_bound_passed(report, project_dir)` 要求报告通过且当前工程内容 SHA-256 仍一致；代码改动后旧通过状态立即作废。未声明自测时对应状态为 `not_run` 并如实列出已完成检查，不伪造通过。`FIRST_LOAD` / `RELOAD` 在 `auto` / `always` 档位下要求当前内容摘要绑定的离屏自测证据，否则返回 `selftest_required` 并转为询问。

## 打包、验签与官方目录

### 构建与验包

```powershell
python scripts/release/build_plugin.py flat_band_opacity --output-dir release
python scripts/release/build_plugin.py integral_demo --output-dir release
python scripts/release/build_plugin.py edc_waterfall --output-dir release
python scripts/release/build_plugin.py voxel_swarm_intro --output-dir release
```

- `scripts/release/build_plugin.py` 只接受 `plugins/<id>/plugin.json` 的 2.0 清单，委托 `bandscope.kernel.packaging.build_package`：只收白名单后缀 `.py .json .md .txt .png .svg .qss`，`tests/` 下只允许 `tests/selftest.json` 与 `tests/ui_selftest.py`；排除隐藏目录、缓存、字节码、实验数据、凭据与历史文件；拒绝符号链接/联接点；上限 512 个文件、64 MiB；禁止自带 `numpy`、`PyQt5`、`vtk`、`vtkmodules`、`pyvista`、`cupy`、`torch` 等宿主已提供依赖。
- 条目按固定顺序写入，时间戳固定为 1980-01-01、权限位固定，同一内容重复打包得到相同 SHA-256；产物为 `BandScope-<id>-<version>.bsplugin` 与 `.sha256`。
- 构建时按当前宿主版本重新执行 `bandscope.kernel.manifest` / `bandscope.kernel.compat` 判定并静态编译检查每个 `.py`；写入后由 `verify_archive` 重开验包（清单可解析、路径安全、入口与自测文件存在、内容与工程一致、不含字节码或禁止依赖）。
- 打包工具链：`scripts/release/build_plugin_catalog.py` 使用 `bandscope.builtin.updates.catalog`、`bandscope.kernel.packaging.inspect_package` 与 `bandscope.kernel.trust` 生成 `plugins-index.json`；基础安装包（两套 spec）只收集 `bandscope.builtin` / `bandscope.contracts` / `bandscope.kernel` 与内置数据，不包含 `plugins/` 源码。

### 签名与来源分级

- 签名验证权威在 `bandscope.kernel.trust`：Ed25519、协议 1，签名输入为「用途前缀 + 原始文件字节」，前缀格式 `bandscope/{purpose}/v1\0`；插件包用途 `plugin`，官方目录用途 `plugins-index`，防止签名挪用。
- `.bsplugin` / `plugins-index.json` 的签名 sidecar 为同名 `.sig`（JSON：`protocol`、`key_id`、`algorithm`、`signature`）；宿主只用 `TRUSTED_PLUGIN_KEYS` 内置公钥（当前 `bandscope-official-2026`）验签，未知密钥、格式错误或验签失败一律拒绝。`scripts/release/generate_plugin_key.py`、`sign_plugin.py`、`plugin_signing.py`、`build_plugin_catalog.py` 与 `publish_matelab.py` 都已改用 `bandscope.kernel.trust`；更新侧由 `bandscope.builtin.updates.trust` 做同样的验签（两边内置公钥保持一致）。
- 来源标签（`bandscope.kernel.trust.describe_source`）：`official`（官方已验证）、`local`（本地未验证/已确认）、`legacy`（历史未验证来源标签）、`invalid`（有签名但验不过直接拒绝）。本地导入时同目录有签名但验不过或密钥未知直接拒绝，不降级为未签名包；没有签名时须由用户在界面确认（`INSTALL` 操作在任何授权档位都要求界面点击），确认后来源为 `local_unsigned`。
- 加载已安装插件前内核会按登记表核对内容目录摘要（`compute_content_digest` 与 `entry.digest` 一致），内容被改动过的插件拒绝加载。

### 官方目录

15 个随附插件由产品清单管理，随 CPU 和 NVIDIA 安装包升级。四个外部官方插件各自维护版本，共用同一套签名包，当前随应用 Release 发布。改动包内代码、资源、自测或兼容声明前先核对已发布版本，内容变化须升版。已发布包保留在原 Release，新目录只指向本次上传的资产。发布前在仓库根运行 `python scripts/validation/verify_v2_plugin_release.py`。

`bandscope.builtin.updates.catalog` 负责官方目录：

- 文件名为 `plugins-index.json`，schema 1，目录自身带 `.sig` 验签；目录记录 `revision`、`generated_at`、`host`（`app_version`、`api_versions`）与 `plugins`（解析后为 `Catalog.entries`）；每个条目包含 `id`、`name`、`version`、`requires_app`、`api_version`、`notes`、`package`（`name`/`url`/`size`/`sha256`）与 `signature`（同结构）。
- 目录解析与兼容评估由 `parse_catalog` / `evaluate_compatibility` / `match_catalog_entry` 完成，状态取 `installable`、`update_available`、`up_to_date`、`incompatible`、`not_in_catalog`；只推荐稳定版本，不选预发布、不自动降级。
- 缓存由 `catalog_cache_dir()` 决定（默认数据根下 `plugins/`，受 `BANDSCOPE_EXTENSION_ROOT` 隔离影响），`store_cached_catalog` 拒绝用更低 `revision` 替换已接受目录；缓存同样验签，损坏或验签失败视为无缓存。
- `CatalogClient`（`fetch_catalog` / `download_package`）经更新源取目录与插件包，核对大小与 SHA-256 并验签，失败时清理半成品；`core.updates` 的 `IUpdateService.fetch_official_catalog()` 与 `download_official_package(entry, target_dir=...)` 封装在线目录与下载；下载成功后由内核 `kernel.plugin_admin` 与 `PluginManager.install_catalog_entry` 校验并安装。
- 官方目录与主程序 Release 使用同一批文件：`plugins-index.json`、`plugins-index.json.sig`、四个 `.bsplugin` 与对应 `.sig`；发布流程见[构建与发布](releasing.md)。

## 安装、生命周期与登记表

插件管理在「设置 → 应用管理 → 插件管理」内嵌页完成。当前页面提供「已安装」「官方目录」「制作工程」三个页签，顶部有「打开制作目录」「从文件夹导入」「刷新」：

- **已安装**：底部「安装插件…」只安装正式 `.bsplugin` 包；列表按名称／版本／状态／设置／操作分列。「设置」按钮仅在插件经 `ext.settings_pages` 贡献了匹配该插件 ID 前缀（`<plugin_id>:` 或 `<plugin_id>.`）的设置页时可用，点击打开对应设置页；操作列为「位置」「停用／启用」「卸载」。
- **官方目录**：显示目录条目（名称／版本／状态／来源），可刷新目录并「安装 / 更新…」；目录来源跟随「更新设置」中选择的更新源（GitHub 或 MatElab），取不到时显示原因且不回退另一来源。
- **制作工程**：列出制作目录中的工程（名称／路径／状态）。

内核 `bandscope.kernel.plugin_manager.PluginManager` 的安装事务顺序：用户界面确认（`INSTALL` 在任何档位都强制界面点击）→ 读取签名来源（有签名但无效/未知密钥返回 `signature_invalid`；无签名按 `local_unsigned`）→ `packaging.verify_archive` 重开验包（旧包返回 `legacy_api_unsupported`，清单/路径/依赖问题返回 `manifest_invalid`）→ 重复 ID 与依赖检查（`file_exists` / `missing_dependency`）→ 原子解包到 `staging/` → 以不可变内容目录 `installed/<plugin_id>/<version>/<digest>/` 落盘并原子替换登记表 → 按策略激活（激活失败返回 `activation_failed` 并保留已安装记录、回写停用状态）。`set_enabled` 与 `uninstall` 立即生效；卸载会停止实例、删除安装内容、登记记录、插件数据目录 `data_root/plugin-data/<plugin_id>/` 与设置文件 `data_root/settings/<plugin_id>.json`。

**磁盘布局**　以下路径相对于当前 `data_root`。安装版首次新装默认为可执行文件旁的 `UserData`，可以在[存储管理](../user-guide.md#存储管理)更改。源码默认沿用 `%LOCALAPPDATA%\BandScope`，显式传入的 `--data-root` 优先。

- `plugins/registry.json`：登记表 `version: 1`，顶层含 `version`、`revision` 与 `plugins` 映射（每项含 `plugin_id`、`version`、`digest`、`path`、`enabled`、`origin`、`key_id`、`package_sha256`、`source`、`installed_at`、`previous_good`）；读改写经根锁 `plugins/lock` 串行化，写入使用同目录临时文件加原子替换；登记表损坏或 schema 未知时保留原文件并报告诊断，绝不以空表覆盖。
- `plugins/installed/<plugin_id>/<version>/<digest>/`：不可变安装内容；内容摘要由相对路径、长度与字节按路径排序计算并跳过字节码缓存。
- `plugins/staging/`：安装/升级暂存目录。
- `plugins/plugins-index.json`、`.sig`、`.meta` 保存已验签的官方目录及其校验信息，随已安装插件迁移。应用内自动下载的插件包及签名暂存在单独缓存目录的 `downloads/`，安装成功后按任务核对并清理。用户自行选择的本地包保留原位。
- `settings/<plugin_id>.json`：插件设置；`plugin-data/<plugin_id>/`：插件 `data_dir`；`trials/`：窗口内试用副本；`projects/`：内核插件管理的制作工程根；`kernel/`：`boot_sentinel.json`、`quarantine.json` 与核心提供者覆盖配置 `config.json`。

启动时内核按 `bandscope/builtin/product_manifest.json` 发现随附插件，再从 `data_root/plugins` 与显式 `--plugin-dir` 发现外部插件；按依赖 DAG 拓扑激活，每个插件实例经封口上下文注册服务/扩展点/订阅，失败或异常按 LIFO 释放并记录恢复通知，核心提供者异常由 `bandscope.kernel.recovery` 的启动哨兵、隔离表与默认回退处理。

## 构建与验证命令

```powershell
python scripts/release/build_plugin.py flat_band_opacity --output-dir release
python scripts/release/build_plugin.py integral_demo --output-dir release
python scripts/release/build_plugin.py edc_waterfall --output-dir release
python scripts/release/build_plugin.py voxel_swarm_intro --output-dir release
python -m unittest discover -s tests/plugins -t . -v
python -m unittest tests.kernel.test_packaging_trust tests.kernel.test_plugin_manager tests.kernel.test_plugin_store tests.kernel.test_projects_trial tests.kernel.test_selftest_runner -v
$env:BANDSCOPE_INVARIANTS_STRICT='1'; python -m unittest tests.architecture.test_pluginization_invariants -v
```

`tests/plugins/` 覆盖 4 个官方插件的业务测试、插件命令重注册与官方插件自测/集成（如 `test_official_plugin_selftests.py`、`test_official_plugins_integration.py`）；内核测试覆盖清单/兼容/打包/验签、登记表与插件管理服务、工程与试用、自测执行与严格模式架构守护。真实模型联调、真实 Blender `.blend` 导出回读、真实 Illustrator `.ai` 转换、NVIDIA 构建、冻结包与断网首启由 Wave 6 / Merge Gate 5 验收，不在开发文档中记为已通过。
