# BandScope 2.0 微内核、插件协议与核心服务契约规范

2026-12-15 · 架构规范（Wave 0 冻结输入） · [总计划](full-pluginization.md) · [全量核销矩阵](full-pluginization-inventory.md) · [多 Agent 任务书](full-pluginization-workstreams.md)

> **本文件是所有并行开发 Agent 的唯一接口权威依据。**
> 任何模块不得私自修改此处定义的协议签名、服务 ID、槽位 ID、错误码或生命周期规则；确需变更时，必须按「任务书」流程向 `R0-Integrator` 提交契约变更请求（含最小单测与兼容影响）并统一发版。

---

## 1. 目录与模块分层约定

```text
bandscope/
  kernel/                 # 常驻微内核（零业务逻辑，不导入 builtin/* 或 plugins/*）
    bootstrap.py          # Qt 初始化顺序、--agent-mcp 分流、内核启动与安全模式入口
    manifest.py           # PluginManifestV2 解析与静态校验（纯数据，无导入执行）
    compat.py             # 2.0 版本与依赖兼容判定（拒绝 <2.0.0 与旧 API 1-7）
    registry.py           # ServiceRegistry、ExtensionPointRegistry、EventBus、Disposable
    provider_policy.py    # 核心基础服务提供者选择、显式切换校验与持久化
    recovery.py           # 崩溃哨兵（booting breadcrumb）、异常捕获、故障隔离与默认回退
    lifecycle.py          # 插件状态机、DAG 激活/逆序卸载、热重载状态迁移、句柄封口
    trial.py              # 窗口内试用管理（隔离临时副本、版本替换、一键/崩溃回退）
    policy.py             # 统一三档授权裁决引擎（ask / auto / always 与强制确认表）
    trust.py              # Ed25519 签名验证与来源分级（bundled / official_signed / local_unsigned / trial）
    packaging.py          # 2.0 .bsplugin 确定性打包、重开验包与工程导入
    projects.py           # 可编辑插件工程目录、50 份修订快照与基线冲突检测
    selftest_runner.py    # 离屏子进程 GUI/交互自测 + 受限进程数值自测统一调度器
  contracts/              # 公共契约层（所有服务、扩展点与数据结构；导入无副作用）
    __init__.py
    errors.py             # 统一异常层级与稳定错误码枚举
    plugin.py             # BandScopePlugin ABC、PluginContext、Disposable、StateSnapshot
    services.py           # 核心服务 ID 常量与 Protocol（Workspace/Data/Compute/Canvas/Persistence/Export/Agent/Updates）
    data.py               # 只读数据快照（Curve/Map2D/Volume3D/Volume4D/AxisSpec/ScanAxisSpec/DataScope）
    compute.py            # TaskHandle、CancelToken、ProgressCallback、ResourceBudget、NumericBlock
    canvas.py             # PointerEvent2D/3D、RaySegment3D、EventAction、OverlaySpec2D/3D、CanvasTool、PageTypeProvider
    persistence.py        # RecipeSchema8、PageStateEnvelope、MissingPluginPlaceholder、ExporterProvider
    agent.py              # AgentToolContribution、AuthorizationClass、TestHarnessDriver
    ui.py                 # 唯一允许导入 PyQt5 的契约文件：IShellService、SlotSpec、AnchorSpec、WidgetFactory、SettingsPageSpec
  builtin/                # 15 个产品随附插件（随安装包离线交付，统一走 PluginManifestV2）
    product_manifest.json # 随附插件总清单（含必需核心服务默认提供者声明与校验和）
    <plugin_id>/          # 每个随附插件含 plugin.json + entry.py + 模块内实现
plugins/                  # 独立分发的官方外部插件（不进基础安装包，单独打包 .bsplugin）
  flat_band_opacity/
  integral_demo/
  edc_waterfall/
  voxel_swarm_intro/
```

---

## 2. 插件清单与入口契约（Plugin API 2.0）

### 2.1 `plugin.json`（`manifest_version: 2`）规范

2.0.0 彻底废弃旧版整数 `api_version`（1/2/3/5/6/7）与扁平 `capabilities` 枚举，统一为声明式服务与扩展点清单：

```json
{
  "manifest_version": 2,
  "id": "my_band_fitter",
  "name": "能带交互拟合",
  "version": "1.0.0",
  "api_version": "2.0",
  "requires_app": ">=2.0.0,<3.0.0",
  "entry_point": "entry:BandFitterPlugin",
  "description": "在 2D 原图拖动控制点实时拟合色散并打开独立交互结果页。",
  "author": "User",
  "provides_services": [
    { "service_id": "plugin.my_band_fitter.engine", "version": "1.0", "role": "extension" }
  ],
  "consumes_services": [
    { "service_id": "core.shell", "version": ">=2.0,<3.0", "optional": false },
    { "service_id": "core.workspace", "version": ">=2.0,<3.0", "optional": false },
    { "service_id": "core.data", "version": ">=2.0,<3.0", "optional": false },
    { "service_id": "core.canvas", "version": ">=2.0,<3.0", "optional": false }
  ],
  "contributes": {
    "ui_slots": ["sidebar.right.cards", "canvas.floating_toolbar"],
    "page_types": ["my_band_fitter:fit_view"],
    "canvas_tools": ["my_band_fitter:drag_fit_2d"],
    "exporters": [],
    "agent_tools": ["my_band_fitter:run_fit"],
    "settings_pages": ["my_band_fitter:settings"]
  },
  "permissions": ["read_data", "workspace_write", "canvas_interact"],
  "selftest": {
    "numeric": "tests/selftest.json",
    "interaction": "tests/ui_selftest.py"
  }
}
```

**强制校验规则（在发现阶段完成，绝不导入 Python 源码）**：
- `manifest_version` 必须为整数 `2`；`api_version` 必须匹配内核支持的 `2.x` 范围（首版 `"2.0"`）。
- 若检测到旧版清单（缺少 `manifest_version` 或 `api_version` 为整数 1–7 或 `requires_app` 不满足 `2.0.0`），`compat.py` 必须返回结构化结果 `LegacyPluginRejected(code="legacy_api_unsupported", message="该插件面向 BandScope 1.x 旧接口（API X），BandScope 2.0 需要 2.0 协议的新版插件。")`，绝不尝试加载。
- `id` 必须匹配 `^[a-z][a-z0-9_.-]{1,63}$`；`builtin.*` 前缀仅允许出现在 `origin == "bundled"` 中，外部插件声明 `builtin.*` 一律拒绝（`reserved_plugin_id`）。
- 外部插件若要提供**核心基础服务替代实现**，必须在 `provides_services` 中显式声明对应 `core.*` ID 且 `role: "core_provider"`，同时满足该服务的契约版本；但**声明本身绝不会自动接管服务**，必须经用户在设置中显式切换。
- `origin` 由内核根据发现路径与验签结果赋值（`bundled` / `official_signed` / `local_unsigned` / `trial`），**绝不信任 `plugin.json` 中自填的来源或权限提升声明**。

### 2.2 插件基类与生命周期（`bandscope/contracts/plugin.py`）

```python
class BandScopePlugin(abc.ABC):
    """所有随附插件与外部插件唯一公共基类。不强制任何 UI 面板方法。"""

    def activate(self, ctx: PluginContext) -> None:
        """注册服务、扩展点、UI 贡献与事件订阅。
        所有注册返回的 Disposable 均由 ctx 自动追踪；若 activate 抛异常，
        内核自动逆序释放本次已注册的全部句柄，保证零半残留。
        """

    def deactivate(self) -> None:
        """可选清理钩子（停止自管资源）。内核在调用 deactivate 后会自动封口
        PluginContext 并释放全部由 ctx 追踪的 Disposable。每个实例保证至多调用一次。
        """

    def export_state(self) -> Optional[dict]:
        """可选：用于热重载（Trial Reload）或提供者切换时的轻量可序列化状态快照。
        必须返回纯 JSON 兼容 dict 并带 'schema_version': int。
        """
        return None

    def restore_state(self, state: dict) -> None:
        """可选：在热重载新实例 activate() 之后由内核调用。
        若抛出异常，内核记录告警并让新实例保持干净默认态，不得导致重载失败崩溃。
        """
```

**`PluginContext` 必须提供**：
- `plugin_id: str`, `version: str`, `origin: PluginOrigin`, `is_trial: bool`, `instance_token: str`
- `get_service(service_id: str, *, required: bool = True)` → 返回经代理封装、带 `instance_token` 校验的服务句柄；一旦插件进入 `deactivating` / `inactive`，任何滞后回调调用该句柄均立即返回 `StalePluginInstanceError` / 结构化 `stale_instance` 回执，绝不修改宿主状态。
- `register_service(service_id: str, impl: Any, *, version: str) -> Disposable`
- `contribute(extension_point: str, item: Any) -> Disposable`
- `subscribe(event_topic: str, handler: Callable) -> Disposable`
- `publish(event_topic: str, payload: Mapping[str, Any]) -> None`
- `track(disposable: Disposable) -> Disposable`（自动纳入实例资源清单，停用时按 LIFO 逆序释放）
- `settings_store() -> PluginSettingsStore`（按 `plugin_id` 隔离的持久化键值存储）
- `logger` / `data_dir`（只读资源根目录，禁止写入临时副本目录）

---

## 3. 微内核：DAG 激活、核心提供者替换与崩溃自愈

### 3.1 必需核心服务列表（`core.*`）

| 服务 ID | 契约接口 | 随附默认提供者 | 缺失是否可运行 |
|---|---|---|---|
| `core.shell` | `IShellService` | `builtin.shell` | 否（必需） |
| `core.workspace` | `IWorkspaceService` | `builtin.workspace` | 否（必需） |
| `core.data` | `IDataService` | `builtin.data` | 否（必需） |
| `core.compute` | `IComputeService` | `builtin.data` | 否（必需） |
| `core.canvas` | `ICanvasService` | `builtin.canvas` | 否（必需） |
| `core.persistence` | `IPersistenceService` | `builtin.persistence` | 否（必需） |
| `core.export` | `IExportService` | `builtin.export` | 否（必需） |
| `core.updates` | `IUpdateService` | `builtin.updates` | 是（降级无在线更新） |
| `core.agent` | `IAgentService` | `builtin.agent` | 是（降级无助手面板） |

### 3.2 核心提供者显式切换与崩溃回退协议（对应决策 D4）

1. **配置存储**：用户配置保存 `core_providers: dict[service_id, plugin_id]`，默认全部指向 `product_manifest.json` 声明的随附默认提供者。
2. **严格切换门禁**：修改 `core_providers` **只能**由用户在「设置 → 核心服务提供者」界面显式操作确认触发（`op_class = REPLACE_CORE_PROVIDER`，强制人工点击）。插件代码与 Agent 工具均无权修改该表。
3. **启动期崩溃哨兵（防启动死循环）**：
   - 启动时，在激活任何非默认核心提供者 `P` 之前，内核原子写入本地哨兵文件 `%LOCALAPPDATA%\BandScope\kernel\boot_sentinel.json`：`{"service_id": S, "plugin_id": P, "attempt_ts": ...}`。
   - 若进程在进入健康态（主窗口首帧渲染完成且全部核心服务自检 `health_check()` 返回 `True`）前发生原生崩溃（进程非正常退出）或未捕获 Python 异常：
     - **Python 异常路径**：内核当场捕获、回滚 `P` 的已注册句柄、将 `P` 写入 `quarantine.json`（含错误栈与摘要）、立即无缝激活随附默认提供者继续启动，并在首屏显示非模态恢复通知条。
     - **原生段错误/硬崩溃路径**：下次启动检测到遗留 `boot_sentinel.json` 未清除，内核直接判定 `P` 启动崩溃，自动将其加入 `quarantine.json`、切回随附默认提供者并弹窗/通知条告知用户，**确保绝不出现二次启动死循环**。
4. **运行期致命故障回退**：
   - 所有跨插件服务代理均包裹受控异常边界。若某非默认核心提供者在运行期抛出未捕获致命错误（`CoreServiceFatalError` 或连续超出健康阈值），内核执行事务性回退：
     1. 尝试调用受影响状态快照；
     2. 停用并隔离故障提供者 `P`；
     3. 激活随附默认提供者并按依赖拓扑重新绑定消费者服务；
     4. 通知用户已自动回退至默认提供者并提供「查看诊断」「重新启用」入口。
5. **随附默认提供者保护**：用户不可卸载或删除随附默认提供者；若随附清单损坏，内核以最小安全窗口（仅含诊断日志与重置按钮）启动并报告完整性错误。

---

## 4. 八大核心服务契约详细规格

### 4.1 外壳与 UI 槽位服务（`IShellService` · `core.shell`）

**核心原则**：界面上每一个可扩展位置都由稳定的 `slot_id` 与相对 `anchor_id` 定义，内置控件与外部插件全部通过同一 `contribute("ui.slot", ...)` 注册。

**首版必须提供的稳定槽位与锚点清单**：

| `slot_id` | 位置说明 | 必须暴露的标准锚点 ID（`anchor_id`） |
|---|---|---|
| `top_toolbar.left` | 顶栏左侧 | `anchor:tb.open_data`, `anchor:tb.source_switcher` |
| `top_toolbar.right` | 顶栏右侧 | `anchor:tb.theme`, `anchor:tb.agent`, `anchor:tb.blender`, `anchor:tb.export`, `anchor:tb.settings` |
| `sidebar.right.cards` | 右侧渲染与分析控制面板（垂直卡片流） | `anchor:card.camera`, `anchor:card.display_target`, `anchor:card.levels`, `anchor:card.opacity`, `anchor:card.denoise` |
| `canvas.floating_toolbar` | 聚焦画布悬浮工具条 | `anchor:tool.crop`, `anchor:tool.selection`, `anchor:tool.slice_xy`, `anchor:tool.slice_xz`, `anchor:tool.slice_yz`, `anchor:tool.path_slice`, `anchor:tool.rotation`, `anchor:tool.edc`, `anchor:tool.slice_dos`, `anchor:tool.export` |
| `canvas.bottom_bar` | 画布底栏（区间条/时间轴/路径底条） | `anchor:bottom.axis_interval`, `anchor:bottom.timeline`, `anchor:bottom.path_strip` |
| `canvas.context_menu` | 1D/2D/3D 画布右键菜单 | `anchor:ctx.analysis_submenu`（即「处理分析」子菜单）, `anchor:ctx.selection`, `anchor:ctx.enhancement`, `anchor:ctx.axis_title`, `anchor:ctx.curve_ops`, `anchor:ctx.recipe` |
| `page_tree.context_menu` | 左侧页面树右键菜单 | `anchor:tree.open_view`, `anchor:tree.duplicate`, `anchor:tree.rename`, `anchor:tree.group`, `anchor:tree.delete` |
| `statusbar.left` / `statusbar.right` | 底部状态栏 | `anchor:status.coords`, `anchor:status.progress`, `anchor:status.agent_pet` |
| `settings.categories` | 设置对话框左侧导航分类 | `anchor:settings.general`, `anchor:settings.plugins`, `anchor:settings.providers`, `anchor:settings.agent`, `anchor:settings.updates` |

**UI 贡献契约（`SlotContribution`）**：
- `item_id: str`（全局唯一，如 `my_plugin:denoise_extra_btns`）
- `slot_id: str`
- `anchor: Optional[AnchorSpec]` — `AnchorSpec(relative_to="anchor:card.denoise", position="after" | "before" | "inside_footer" | "inside_header")`
- `order: float = 100.0`（同锚点相对位置按 `order` 升序，再按 `item_id` 字典序稳定排序）
- `when: VisibilityPredicate` — 支持声明式条件（如 `view_kinds=("2d", "3d", "1d", "custom", "empty")`、`has_source=True/False`、`page_kinds=(...)` 或自定义纯函数 `Callable[[WorkspaceContext], bool]`）
- `widget_factory: Callable[[QWidget, PluginContext], QWidget]`（用于卡片/工具栏/底栏/设置页）或 `action_factory`（用于菜单项/工具按钮）
- **去噪下按钮探针保障**：任何插件只要声明 `slot_id="sidebar.right.cards"`、`anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after")`（或 `"inside_footer"`），外壳服务保证将该控件精确渲染在去噪卡片下方，并自动应用主题样式、滚动区重排和停用销毁。

**命令与快捷键服务**：
- `register_command(command_id: str, title: str, handler: Callable, *, shortcut: str = "", when: Optional[VisibilityPredicate] = None) -> Disposable`
- `execute_command(command_id: str, **kwargs) -> CommandReceipt`
- `show_toast(level: str, message: str, *, action_label: str = "", action_callback: Optional[Callable] = None)`
- `current_theme() -> str` / `set_theme(name: str)` / 主题变更事件 `shell.theme_changed`

---

### 4.2 工作区与两级空白视图服务（`IWorkspaceService` · `core.workspace`）

**核心原则**：严格分离「数据源会话（Source）」「页面记录（Page）」「视图槽位（View）」三层身份。登记结果页与打开新视图绝不混淆。

**数据模型**：
- `SourceRecord(source_id, display_name, file_path, shape, dims, is_active, data_generation)`
- `PageRecord(page_id, source_id, parent_page_id, page_kind, owner_plugin_id, title, is_custom_title, state_version, provenance, created_at)`
- `ViewRecord(view_id, slot_index, view_state: Literal["bound", "empty"], page_id: Optional[str], source_id: Optional[str], is_focused: bool, is_zoomed: bool)`
- 硬约束：`MAX_VIEWS = 6`；视图关闭（`close_view`）只关视口、**不删页面**；删除页面（`delete_page`）级联删除其子页、保护主页不被误删、并清理对应打开视图。

**必需方法与结构化回执（`WorkspaceReceipt`）**：

```python
@dataclass(frozen=True)
class WorkspaceReceipt:
    ok: bool
    code: str                         # "ok" | "view_limit" | "not_found" | "inactive_source" | "protected_page" | "unsupported_page_kind" | "stale_instance"
    message: str                      # 可直接向用户展示的白话原因
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    view_id: Optional[str] = None
    page_registered: bool = False     # 明确区分是否已写入页面树
    view_opened: bool = False         # 明确区分是否在左侧网格新开了视口
    focused: bool = False             # 明确区分焦点是否已转移
```

1. **Level 1 空白视图槽（对应决策 D6）**：
   - `open_empty_view(*, activate: bool = True) -> WorkspaceReceipt`
     - 若当前视口数 `< MAX_VIEWS`：新增一个 `ViewRecord(view_state="empty", page_id=None, source_id=None)`；**不向页面树插入任何节点**，不参与配方保存与导出；视口内渲染空槽占位引导（支持拖入页面树任意页面、点击槽头选择器绑定已有页面、或由插件调用 `attach_page_to_view` 填充）。
     - 若已满 6 格：返回 `WorkspaceReceipt(ok=False, code="view_limit", message="当前已有 6 个视图，无法继续新增空白视图。", view_opened=False)`，绝不覆盖已有视图。
   - `attach_page_to_view(view_id: str, page_id: str, *, activate: bool = True) -> WorkspaceReceipt`
     - 将已登记页面绑定到指定视口（含空视图槽），切换为 `view_state="bound"` 并触发画布挂载。
2. **复制当前视图 / 页面**：
   - `duplicate_page(page_id: Optional[str] = None, *, open_view: bool = True, activate: bool = True, title: Optional[str] = None) -> WorkspaceReceipt`
     - 省略 `page_id` 时取当前聚焦视口绑定的页面；若当前聚焦视口为空槽或无页面，返回 `code="no_source_page"`。
     - 复制出独立的 `PageRecord`（独立参数、独立显示样式/色阶/相机/选区，共享只读原始数据体）；`open_view=True` 且满 6 格时，根据 `fail_on_view_limit: bool = False` 明确处理：默认仍保留已登记副本并返回 `page_registered=True, view_opened=False, code="view_limit"`（与界面一致），Agent/调用方可按需传 `fail_on_view_limit=True` 做预检拒绝。
3. **通用建页与 Level 2 自定义页**：
   - `create_page(page_kind: str, *, source_id: Optional[str] = None, parent_page_id: Optional[str] = None, params: Mapping[str, Any] = ..., title: str = "", open_view: bool = False, activate: bool = False, target_view_id: Optional[str] = None) -> WorkspaceReceipt`
     - `page_kind` 必须已注册于 `ext.page_types`（涵盖内置主页、切片、曲线、2D 数值图以及外部插件注册的任意自定义交互页/自定义空白画布页）。
     - 支持 `source_id=None` 的无数据来源页（如插件自定义空白画布/综合对比台），只要该 `PageTypeProvider` 声明 `requires_source = False`。
     - 严禁抢焦点规则：`activate=False` 时只在页面树（或后台指定槽）登记，绝不抢走用户当前焦点视图。
4. **查询与控制**：
   - `list_sources()`, `active_source_id()`, `switch_source(source_id)`
   - `list_pages(source_id=None)`, `get_page(page_id)`, `rename_page(page_id, title)`, `delete_page(page_id)`
   - `list_views()`, `active_view()`, `active_page()`, `open_page_in_new_view(page_id, *, activate=True)`, `activate_view(view_id)`, `activate_page(page_id)`, `swap_views(view_a, view_b)`, `close_view(view_id)`, `set_view_zoomed(view_id, zoomed)`
   - 事件：`workspace.source_changed`, `workspace.page_created`, `workspace.page_updated`, `workspace.page_deleted`, `workspace.view_opened`, `workspace.view_closed`, `workspace.focus_changed`。

---

### 4.3 数据与计算调度服务（`IDataService` & `IComputeService` · `core.data`, `core.compute`）

**核心原则**：原始实验强度永远只读（`array.flags.writeable == False`）；**强制显式区分当前显示视图快照与原始帧序列**（防止 4D 数据误把单帧当全帧或把全帧当单帧算）。

1. **只读数据抓取（`IDataService`）**：
   - `capture_view_data(view_id: Optional[str] = None, page_id: Optional[str] = None, *, scope: Literal["displayed_current", "page_raw", "source_raw"] = "displayed_current") -> DataSnapshot`
     - `displayed_current`：精确返回当前视图正在呈现的数据状态——若是 4D 数据处于单帧显示，返回该单帧 3D 体与帧元数据；若处于时间区间求和，返回区间求和后的 3D 体与区间元数据；若为 2D 切片且含裁剪/旋转/去噪，返回对应二维数组与真实物理坐标及旋转/翻转元信息。
     - `page_raw`：返回该页未经过显示映射（色阶/翻转）的原始物理数值，保留该页裁剪、时间区间与掩膜语义。
     - `source_raw`：返回所属数据源完整 3D/4D 原始只读体（惰性分块持有，访问 `.blocks(axis, size, overlap, cancel)` 按块读取，**沿扫描轴 `T` 永不切分**）。
   - `AxisSpec(role, label, unit, values, is_monotonic, is_uniform, is_flipped_display)` — 无单位时 `unit == ""`，绝不擅自补 `eV` 或 `Å⁻¹`；仅 `scan_type == "time"` 缺单位时按实验室约定转述 `"fs"`。
   - `register_derived_volume(result: NumericVolumeResult, *, activate: bool = False) -> SourceReceipt` — 原子写临时 NPZ → 重开核对 → 不覆盖提交 → 打开为独立数据源，不改原数据源。
2. **后台计算与资源管控（`IComputeService`）**：
   - `submit_task(fn, *, inputs, params, title="", owner_plugin_id, data_generation, timeout=60.0, heavy=False, on_finished=None) -> TaskHandle`
   - 保持并统一既有安全上限：输入/输出体积估算上限 `512 MiB`、1D 曲线上限 `200,000` 点、曲线组上限 `12` 条、2D 网格上限 `4,000,000` 单元格；超限在物化前即返回 `resource_limit`。
   - 协作式 `CancelToken` + `progress(fraction, message)`；数据代次（`data_generation`）变化、页面删除、插件实例替换/卸载时自动请求取消并**丢弃所有迟到结果**。
   - CPU / CUDA 后端透明查询（`active_backend()`, `is_cuda_available()`），所有数值算法在无 CUDA 环境必须可回退 CPU。

---

### 4.4 画布渲染、2D/3D 原图交互与自定义页面服务（`ICanvasService` · `core.canvas`）

本服务是实现「自定义交互式结果页」与「2D/3D 原图交互工具」的基石，所有内置工具（裁剪、框选、局部增强框、2D 路径切片、切片定位器）与外部插件全部运行在同一套接口之上。

#### A. 页面类型扩展点（`ext.page_types` → `PageTypeProvider`）

```python
class PageTypeProvider(Protocol):
    page_kind: str                    # 如 "builtin:home"、"builtin:axis_integral"、"my_plugin:fit_view"
    display_name: str
    requires_source: bool             # False 允许无数据来源页（如自定义空白画布）
    can_duplicate: bool
    surface_kind: Literal["1d", "2d", "3d", "custom_widget"]

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: PluginContext) -> dict: ...
    def compute_render_model(self, page: PageRecord, data: IDataService, cancel: CancelToken) -> Any: ...
    def create_view_controller(self, view_id: str, page: PageRecord, parent_widget: QWidget, ctx: PluginContext) -> PageViewController: ...
    def serialize_page(self, page: PageRecord) -> dict: ...
    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> dict: ...
    def export_payload(self, page: PageRecord, format_id: str, data: IDataService) -> ExportPayload: ...
```

- 当 `surface_kind == "custom_widget"` 时：`create_view_controller` 返回的 `PageViewController` 提供自己的 `QWidget`（内可自由放置 Matplotlib 画布、PyQtGraph/自定义 QPainter 画布、参数条、表格、交互按钮等），由 `builtin.canvas` + `builtin.workspace` 负责将其装入 ViewGrid 视口、绘制圆角与聚焦描边、转发主题切换、并在热重载时调用 `export_view_state() / restore_view_state()`、关闭或停用插件时调用 `dispose()`！
- 当 `surface_kind in {"1d", "2d", "3d"}` 时：插件可直接复用 BandScope 内置的高性能 1D/2D（`BandScopeFigureCanvas`，含分数 DPI 修复、坐标提示、E 翻转、Z 旋转）与 3D（VTK/PyVista 体渲染、CUDA 显示映射、切片定位器）渲染面，自动获得色阶、色带、视角、缩放与工具叠加能力！

#### B. 2D/3D 原图交互工具扩展点（`ext.canvas_tools` → `CanvasToolProvider`）

```python
class EventAction(Enum):
    CONSUME = "consume"           # 工具消费本事件，阻止相机旋转/平移/缩放或下层默认处理
    PASS_THROUGH = "pass_through" # 放行给画布默认相机手势（旋转、滚轮缩放、右键菜单等）

@dataclass(frozen=True)
class PointerEvent2D:
    view_id: str
    page_id: str
    phase: Literal["press", "move", "release", "double_click", "wheel", "cancel"]
    button: Literal["left", "right", "middle", "none"]
    modifiers: frozenset[str]                  # {"shift", "ctrl", "alt"}
    viewport_xy: tuple[float, float]           # 逻辑像素坐标
    data_xy: Optional[tuple[float, float]]     # 已自动换算 E 轴翻转与 Z 轴旋转后的物理数据坐标
    in_axes: bool
    pixel_tolerance_data: tuple[float, float]  # 0.5 逻辑像素对应的数据容差（防高 DPI 与 matplotlib 版本漂移）
    hit_overlay_id: Optional[str]              # 命中的本工具叠加层图形 ID
    hit_handle_id: Optional[str]               # 命中的可拖动手柄 ID
    wheel_delta: float = 0.0

@dataclass(frozen=True)
class RaySegment3D:
    origin_world: tuple[float, float, float]
    direction_world: tuple[float, float, float]        # 单位方向向量
    entry_world: Optional[tuple[float, float, float]]  # 与当前数据体包围盒的交入点（未相交为 None）
    exit_world: Optional[tuple[float, float, float]]   # 交出点
    entry_voxel: Optional[tuple[float, float, float]]  # 对应连续体素坐标 (i, j, k)
    exit_voxel: Optional[tuple[float, float, float]]
    entry_data: Optional[tuple[float, float, float]]   # 对应物理坐标 (x, y, E)
    exit_data: Optional[tuple[float, float, float]]

@dataclass(frozen=True)
class PointerEvent3D:
    view_id: str
    page_id: str
    phase: Literal["press", "move", "release", "double_click", "wheel", "cancel"]
    button: Literal["left", "right", "middle", "none"]
    modifiers: frozenset[str]
    viewport_xy: tuple[float, float]
    ray: RaySegment3D                          # 穿过当前半透明三维体的数据射线与交线段
    hit_overlay_id: Optional[str]              # 命中的 3D 叠加层（如盒子面/控制点/轨迹点）
    hit_handle_id: Optional[str]
    hit_world_xyz: Optional[tuple[float, float, float]]
    display_scope: Literal["single_frame", "time_interval_sum", "static_3d"]
    frame_index: Optional[int]
    time_interval: Optional[tuple[float, float]]
    wheel_delta: float = 0.0
```

**输入仲裁与互斥硬规则**：
1. **工具互斥组（`exclusivity_group`）**：裁剪、框选、路径选点、局部增强拖动与外部自定义原图工具默认归属 `"pointer_tool"` 互斥组。激活同组新工具时，画布服务自动对旧工具触发 `on_deactivate(view_id, reason="preempted")`，旧工具立即释放指针捕获并清理其临时草稿图形，**但不得破坏旧工具已提交的持久叠加层**。
2. **相机 vs 工具优先级（尤其是 3D 体视图）**：
   - 当某工具在 `view_id` 处于激活状态时，鼠标按下事件优先派发给 `tool.on_pointer_event(event)`；
   - 若工具返回 `EventAction.CONSUME`，画布锁定本次手势直到 `release` 或 `cancel`（期间 VTK 相机轨道器不接管鼠标，所有 `move` 事件直达该工具，支持在 3D 视图中流畅拖动手柄/选区盒/沿射线采点）；
   - 若工具返回 `EventAction.PASS_THROUGH`（例如未点中控制点、或按住右键/中键/空白区），事件无缝交给 VTK 相机旋转/平移/缩放！
3. **强制取消与零残留时机**：以下任一事件发生时，画布服务强制触发活动工具 `on_pointer_event(phase="cancel")` 并确保输入权归还：
   - 用户按下 `Esc`；
   - 视图切换绑定页面、视图关闭或失焦销毁；
   - 旋转预览触发或坐标轴重设；
   - 所属插件停用、重载或崩溃。
4. **坐标系辅助工具方法（`ICanvasService` 直接提供）**：
   - `map_2d_viewport_to_data(view_id, vx, vy)` / `map_2d_data_to_viewport(view_id, x, y)`
   - `pick_3d_ray(view_id, vx, vy) -> RaySegment3D`
   - `sample_volume_along_ray(view_id, ray, *, samples=256, scope="displayed_current") -> RayProfile3D`（返回沿射线穿过当前显示体的坐标数组、体素坐标数组与三线性插值强度数组，让 3D 寻峰插件一行代码拿到视线剖面！）
   - `map_3d_world_to_data(view_id, xyz)` / `map_3d_data_to_world(view_id, data_xyz)` / `map_3d_world_to_display(view_id, xyz)`

#### C. 声明式 2D/3D 叠加层引擎（`IOverlayLayer`）

- 每个插件通过 `canvas.acquire_overlay_layer(view_id, layer_id, *, z_order=50) -> OverlayLayerHandle` 获取按 `(view_id, owner_plugin_id, layer_id)` 严格隔离的叠加层。
- **2D 原语**：`Point2D` / `Handle2D(hit_id, data_xy, hit_radius_px, cursor, style)`、`Polyline2D`、`Polygon2D`、`Rect2D`、`Line2D`、`Text2D`、`CurveOverlay2D`、`ImageOverlay2D`。
- **3D 原语**：`Point3D` / `Handle3D(hit_id, data_xyz, radius_px, style)`、`Polyline3D`、`Box3D(hit_id, bounds_data, selectable_faces=True, style)`、`Plane3D`、`Label3D`、`ParticleCloud3D(positions, landing, scalars, alpha, size, shape)`（承接体素蜂群入场/裁剪退场吸回/双视图定向迁移的逐体素揭示通道！）。
- **体渲染显示钩子扩展点（`ext.volume_display_hooks`）**：支持只读接收能量轴/显示范围并提交沿能量轴不透明度倍率（承接 `flat_band_opacity`），不改原始强度与数值导出。
- **自动清理保证**：插件停用、重载或抛错时，画布服务按 `owner_plugin_id` 自动摘除该插件在全部视图上的所有叠加层与显示钩子并补刷一帧，绝不留「幽灵线条/幽灵盒子」。

---

### 4.5 持久化与导出服务（`IPersistenceService` & `IExportService` · `core.persistence`, `core.export`）

1. **配方容器 Schema 8（`bandscope/core/view_recipe.py` 升级）**：
   - 保留 Schema 1–7 完整向后读取与确定性迁移链（`schema 1 → 2 → 3 → 4 → 5 → 6 → 7 → 8`）。
   - Schema 8 每个页面记录统一为：
     ```json
     {
       "page_id": "...",
       "parent_page_id": "...",
       "page_kind": "builtin:axis_integral",
       "owner_plugin_id": "builtin.slicing",
       "plugin_version": "2.0.0",
       "plugin_schema_version": 1,
       "title": "...",
       "display_state": { "...": "..." },
       "payload": { "...": "..." }
     }
     ```
   - **未绑定空视图槽（Level 1）规则**：`view_state == "empty"` 的视口**不写入**配方页面列表（也不阻塞配方保存）。
   - **缺失插件无损占位规则（对应决策 D7）**：读取配方时若 `page_kind` 未在 `ext.page_types` 注册：
     - 工作区仍创建对应 `PageRecord`，`page_kind` 保留原值，渲染由 `builtin.persistence` 提供的 `MissingPluginPlaceholderView`（展示原 `page_kind`、`owner_plugin_id`、需求版本与「前往插件管理安装/启用」提示）；
     - 原始 `payload`、`display_state`、`provenance` **逐字节原样保留**，再次保存配方时无损写回；
     - 对该占位页请求导出时明确返回 `ExportReceipt(ok=False, code="plugin_provider_missing", message=...)`，**严禁静默退化为主页或按 `energy_dos` 导出**。
2. **导出扩展点（`ext.exporters` → `ExporterProvider`）**：
   - 支持表格（`csv`/`txt`/`mat`/`npz`）、出版图（`png`/`pdf`/`svg`）、定标数据体（`calibrated_npz`/`calibrated_mat`）、Blender 工程（`blender_project`，保留 schema 7–13 兼容）。
   - 每个 `PageTypeProvider` 显式声明支持的 `export_formats`；不支持时返回 `unsupported_format`，零静默降级。

---

### 4.6 Agent 2.0、离屏 GUI/交互自测宿主与统一授权策略（`IAgentService` · `core.agent`）

1. **动态工具与能力发现（彻底消灭文档/代码脱节）**：
   - 任何随附插件与外部插件通过 `contribute("agent.tools", AgentToolContribution(...))` 注册工具（含参数 JSON Schema、单位约束、适用页型、操作等级、白话描述、示例）。
   - Agent 聊天工具集、`query_plugin_api` 离线参考与 MCP 工具列表**全部由实时注册表动态生成**，不再在 `tools.py` 或 `api_reference.py` 里手工硬编码枚举。
   - 制作模式额外新增实时自省工具：
     - `inspect_plugin_contracts(topic)`：查询 2.0 全部核心服务签名、可用 `slot_id` / `anchor_id`、2D/3D 工具与叠加层原语、完整范例代码；
     - `test_plugin_interaction(project_id, *, timeout=45)`：调用**离屏子进程 GUI/交互自测宿主**执行插件的 `tests/ui_selftest.py`（以及 `tests/selftest.json` 数值自测）。
2. **离屏子进程 GUI/交互自测宿主（`bandscope/kernel/selftest_runner.py` · 对应决策 D8）**：
   - **进程隔离**：拉起独立子进程，施加 Windows Job Object（内存、进程数、超时硬限）+ 临时用户设置目录 + 临时插件目录 + 合成 2D/3D/4D 测试数据，**绝不触碰用户真实设置、真实实验文件或主窗口运行态**。
   - **Windows VTK 离屏安全规则**（严格遵守 `docs/development/testing.md` 实测约束）：
     - 子进程运行在 `QT_QPA_PLATFORM=offscreen` 下；
     - 2D 画布使用真实 `BandScopeFigureCanvas`（Matplotlib Agg 后端）；
     - 3D 画布使用 **`OffscreenCanvas3DTestSurface`**（基于 VTK `SetOffScreenRendering(True)` 或纯数学射线/包围盒投影 + 声明式叠加层状态机，**禁止在 `offscreen` Qt 平台上嵌入原生 Win32 `QVTKRenderWindowInteractor`**，彻底规避 Windows 离屏原生崩溃！）；
     - 另提供原生桌面环境专用验收模式（`--native-window`，`QT_QPA_PLATFORM=windows`）供 Wave 6 独立验证真实嵌入式 VTK 交互。
   - **自测脚本接口（`tests/ui_selftest.py` → `def run(driver: TestHarnessDriver) -> None`）**：
     - `driver.load_synthetic_data("2d" | "3d" | "4d_scan")`
     - `driver.find_slot_widgets(slot_id, anchor_id=...)` / `driver.click_widget(object_name_or_text)` / `driver.set_control_value(...)`
     - `driver.dispatch_2d_pointer(view_id, phase, data_xy=..., button="left", modifiers=...)`
     - `driver.dispatch_3d_pointer(view_id, phase, viewport_xy=..., ray=..., button="left", modifiers=...)`
     - `driver.workspace()`（断言视图数、空视图槽状态、复制页独立性、自定义交互页挂载与可见性）
     - `driver.overlays(view_id)`（断言 2D/3D 叠加层原语数量、坐标与 `Esc`/退出/停用后零残留）
     - `driver.trigger_hot_reload()`（断言热重载后状态恢复与无旧实例泄漏）
     - `driver.unload_plugin()`（断言无泄漏线程、定时器或未释放句柄）
     - 返回结构化 JSON 报告（绑定当前工程内容 SHA-256 摘要，代码一改旧通过状态立即作废）。
3. **统一三档授权策略矩阵（`bandscope/kernel/policy.py` · 修复历史冲突）**：

| 操作类别（`op_class`） | `ask`（每次询问） | `auto`（自动授权） | `always`（始终允许） | 附加硬门禁 |
|---|---|---|---|---|
| `READ`（读工作区/契约/静态检查/合成自测/离屏自测） | 询问 | 自动 | 自动 | 仅限已授权来源或合成数据 |
| `PROJECT_EDIT` / `FIX_CODE`（读写插件工程文件） | 询问 | 自动 | 自动 | 基线摘要防冲突、留修订快照 |
| `SENSITIVE`（调控件/运行插件动作/删页） | 询问 | 自动 | 自动 | 绑定目标校验与切画面确认卡 |
| `FIRST_LOAD` / `RELOAD`（主窗口进程内试用加载与重载） | **询问（核对源码）** | **条件自动** | **条件自动** | **`auto`/`always` 必须先通过静态检查 + 离屏自测（内容摘要一致）；主窗口持久展示进程内风险提示与「一键回滚」；加载或运行抛错自动回滚上一版/已安装版** |
| `EXPORT`（向已授权目录导出文件） | 询问 | 询问 | 自动 | 不覆盖、原子写；未授权目录一律拒绝 |
| `INSTALL`（永久安装插件 / 导出 `.bsplugin`） | **强制界面点击** | **强制界面点击** | **强制界面点击** | 模型永不可自批 |
| `REPLACE_CORE_PROVIDER`（切换核心基础服务提供者） | **强制界面点击** | **强制界面点击** | **强制界面点击** | 仅限设置页人工确认，模型永不可调用 |
| `CHOICE`（澄清/计划确认/目标确认/Skill 确认） | **强制用户选择** | **强制用户选择** | **强制用户选择** | 模型永不可替用户拍板 |

---

## 5. 统一错误码约定（`bandscope/contracts/errors.py`）

所有服务回执与 Agent/MCP 返回均使用以下稳定英文错误码（附可读中文 `message`）：
- **内核与生命周期**：`legacy_api_unsupported`、`manifest_invalid`、`reserved_plugin_id`、`missing_dependency`、`cyclic_dependency`、`signature_invalid`、`provider_conflict`、`provider_quarantined`、`stale_instance`、`plugin_not_loaded`、`activation_failed`、`reload_rolled_back`
- **工作区与视图**：`view_limit`、`source_not_found`、`inactive_source`、`page_not_found`、`view_not_found`、`no_source_page`、`protected_page`、`unsupported_page_kind`、`view_not_open`
- **数据与计算**：`input_unavailable`、`data_generation_stale`、`resource_limit`、`invalid_params`、`cancelled`、`timeout`、`task_busy`、`output_validation_failed`
- **画布与交互**：`surface_unavailable`、`tool_not_registered`、`tool_preempted`、`invalid_coordinates`、`overlay_invalid`
- **持久化、导出与授权**：`recipe_invalid`、`plugin_provider_missing`、`unsupported_format`、`file_exists`、`not_authorized`、`confirmation_required`、`selftest_required`、`selftest_failed`
