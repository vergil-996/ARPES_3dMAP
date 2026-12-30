# -*- coding: utf-8 -*-
"""核心服务 ID、扩展点 ID、事件主题、工作区数据模型与八大核心服务的 Protocol。

纯数据模块：零 Qt/VTK 导入，导入无副作用。跨模块类型只在 ``TYPE_CHECKING`` 下
引用，运行期不产生循环导入。``IShellService`` 属于界面契约，位于 ``ui.py``。

R0 裁定（Wave 0 冻结）：
- 清单模型 ``PluginManifestV2`` 的唯一定义在 ``plugin.py``，内核解析器复用它。
- 回执错误码统一采用 ``errors.ErrorCode`` 的细分取值（``source_not_found`` /
  ``page_not_found`` / ``view_not_found``），不再使用笼统的 ``not_found``。
- ``ICanvasService`` 增补工具激活/查询方法（``activate_tool`` / ``deactivate_tool`` /
  ``active_tool``）：扩展点只负责注册，仲裁与互斥必须由画布服务统一持有。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from bandscope.contracts.agent import AgentToolContribution, SelfTestReport
    from bandscope.contracts.canvas import (
        CanvasTool,
        OverlayLayerHandle,
        OverlaySpec,
        PageViewController,
        PointerEvent2D,
        PointerEvent3D,
        RayProfile3D,
        RaySegment3D,
    )
    from bandscope.contracts.compute import CancelToken, ProgressCallback, TaskHandle
    from bandscope.contracts.data import (
        AxisSpec,
        DataScopeLiteral,
        DataSnapshot,
        NumericVolumeResult,
        SourceReceipt,
    )
    from bandscope.contracts.persistence import (
        ExportPayload,
        ExportReceipt,
        PageStateEnvelope,
        PersistenceReceipt,
        RecipeSchema8,
    )
    from bandscope.contracts.plugin import Disposable

# --------------------------------------------------------------------------- 服务 ID

CORE_SHELL = "core.shell"
CORE_WORKSPACE = "core.workspace"
CORE_DATA = "core.data"
CORE_COMPUTE = "core.compute"
CORE_CANVAS = "core.canvas"
CORE_PERSISTENCE = "core.persistence"
CORE_EXPORT = "core.export"
CORE_UPDATES = "core.updates"
CORE_AGENT = "core.agent"

#: 缺失即无法运行的核心服务。
REQUIRED_CORE_SERVICES: Tuple[str, ...] = (
    CORE_SHELL,
    CORE_WORKSPACE,
    CORE_DATA,
    CORE_COMPUTE,
    CORE_CANVAS,
    CORE_PERSISTENCE,
    CORE_EXPORT,
)

#: 可降级运行的核心服务（无在线更新 / 无助手面板）。
OPTIONAL_CORE_SERVICES: Tuple[str, ...] = (CORE_UPDATES, CORE_AGENT)

ALL_CORE_SERVICES: Tuple[str, ...] = REQUIRED_CORE_SERVICES + OPTIONAL_CORE_SERVICES

#: 核心服务契约版本。
SERVICE_CONTRACT_VERSION = "2.0"

# --------------------------------------------------------------------------- 扩展点

EXT_UI_SLOTS = "ui.slot"
EXT_PAGE_TYPES = "ext.page_types"
EXT_CANVAS_TOOLS = "ext.canvas_tools"
EXT_EXPORTERS = "ext.exporters"
EXT_AGENT_TOOLS = "agent.tools"
EXT_VOLUME_DISPLAY_HOOKS = "ext.volume_display_hooks"
#: 外壳结构性区域（左侧页面树面板、中央视图网格）。
EXT_SHELL_REGIONS = "ext.shell_regions"
#: 设置窗口的设置页贡献。
EXT_SETTINGS_PAGES = "ext.settings_pages"
#: 离屏自测用的画布测试面（内核不得导入 builtin，只能经扩展点取用）。
EXT_CANVAS_TEST_SURFACES = "ext.canvas_test_surfaces"
#: 源级共享变换（如去噪）：数据服务在抓取快照时按注册顺序应用。
EXT_SOURCE_TRANSFORMS = "ext.source_transforms"

#: 10 个 2.0 经典公共扩展点（与 ``PluginContributions`` 字段一一对应）。
ALL_EXTENSION_POINTS: Tuple[str, ...] = (
    EXT_UI_SLOTS,
    EXT_PAGE_TYPES,
    EXT_CANVAS_TOOLS,
    EXT_EXPORTERS,
    EXT_AGENT_TOOLS,
    EXT_VOLUME_DISPLAY_HOOKS,
    EXT_SHELL_REGIONS,
    EXT_SETTINGS_PAGES,
    EXT_CANVAS_TEST_SURFACES,
    EXT_SOURCE_TRANSFORMS,
)

#: 2.0.6+ 受控具名公共扩展点（由对应随附插件经 ``ctx.extensions.define_point`` 发布）。
EXT_DENOISE_METHODS = "ext.denoise_methods"
EXT_DATA_READERS = "ext.data_readers"
EXT_COLORMAPS = "ext.colormaps"
EXT_PATH_SAMPLERS = "ext.path_samplers"
EXT_SPECTRAL_ANALYSES = "ext.spectral_analyses"
EXT_CALIBRATION_SOLVERS = "ext.calibration_solvers"

MANAGED_PUBLIC_EXTENSION_POINTS: Tuple[str, ...] = (
    EXT_DENOISE_METHODS,
    EXT_DATA_READERS,
    EXT_COLORMAPS,
    EXT_PATH_SAMPLERS,
    EXT_SPECTRAL_ANALYSES,
    EXT_CALIBRATION_SOLVERS,
)


@dataclass(frozen=True)
class ExtensionPointContractSpec:
    """公共扩展点的唯一契约元信息（供清单校验、Agent 自省、模板与文档共享）。"""

    point_id: str
    owner_plugin_id: str
    manifest_field: Optional[str] = None
    entry_kind: str = "contribution"  # slot | anchor | region | dynamic | contribution | controlled
    invocation: str = "legacy"  # legacy | controlled
    default_version: str = "1.0"
    description: str = ""


PUBLIC_EXTENSION_POINT_SPECS: Tuple[ExtensionPointContractSpec, ...] = (
    ExtensionPointContractSpec(
        point_id=EXT_UI_SLOTS,
        owner_plugin_id="builtin.shell",
        manifest_field="ui_slots",
        entry_kind="slot",
        invocation="legacy",
        description="向外壳稳定槽位与锚点贡献控件或动作（可含槽位、锚点或动态条目 ID）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_PAGE_TYPES,
        owner_plugin_id="builtin.workspace",
        manifest_field="page_types",
        entry_kind="contribution",
        invocation="legacy",
        description="可持久化的页面类型提供者（含数据语义、渲染模型、控制器与序列化）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_CANVAS_TOOLS,
        owner_plugin_id="builtin.canvas",
        manifest_field="canvas_tools",
        entry_kind="contribution",
        invocation="legacy",
        description="2D/3D 画布交互工具。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_EXPORTERS,
        owner_plugin_id="builtin.export",
        manifest_field="exporters",
        entry_kind="contribution",
        invocation="legacy",
        description="导出格式提供者（声明适用页型与数据范围）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_AGENT_TOOLS,
        owner_plugin_id="builtin.agent",
        manifest_field="agent_tools",
        entry_kind="dynamic",
        invocation="legacy",
        description="Agent 动态工具目录贡献。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_SETTINGS_PAGES,
        owner_plugin_id="builtin.shell",
        manifest_field="settings_pages",
        entry_kind="anchor",
        invocation="legacy",
        description="设置窗口中的分类与插件设置页。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_VOLUME_DISPLAY_HOOKS,
        owner_plugin_id="builtin.canvas",
        manifest_field="volume_display_hooks",
        entry_kind="contribution",
        invocation="legacy",
        description="只读体渲染显示倍率钩子。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_SHELL_REGIONS,
        owner_plugin_id="builtin.shell",
        manifest_field="shell_regions",
        entry_kind="region",
        invocation="legacy",
        description="外壳结构性区域（左侧页面树、中央视图区）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_CANVAS_TEST_SURFACES,
        owner_plugin_id="builtin.canvas",
        manifest_field="canvas_test_surfaces",
        entry_kind="contribution",
        invocation="legacy",
        description="离屏交互自测使用的 2D/3D 画布测试面。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_SOURCE_TRANSFORMS,
        owner_plugin_id="builtin.data",
        manifest_field="source_transforms",
        entry_kind="contribution",
        invocation="legacy",
        description="数据快照抓取时应用的源级共享变换（如已提交去噪管线）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_DENOISE_METHODS,
        owner_plugin_id="builtin.denoise",
        manifest_field=None,
        entry_kind="controlled",
        invocation="controlled",
        default_version="1.0",
        description="去噪管线算法步骤（内置与第三方算法同权接入“添加去噪步骤”）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_DATA_READERS,
        owner_plugin_id="builtin.data",
        manifest_field=None,
        entry_kind="controlled",
        invocation="controlled",
        default_version="1.0",
        description="数据文件格式探测、多数据集枚举与只读数据源准备。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_COLORMAPS,
        owner_plugin_id="builtin.display_controls",
        manifest_field=None,
        entry_kind="controlled",
        invocation="controlled",
        default_version="1.0",
        description="具名色带（含可序列化采样表与特殊值策略）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_PATH_SAMPLERS,
        owner_plugin_id="builtin.slicing",
        manifest_field=None,
        entry_kind="controlled",
        invocation="controlled",
        default_version="1.0",
        description="路径切片采样器（复用原路径编辑器与坐标体系）。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_SPECTRAL_ANALYSES,
        owner_plugin_id="builtin.spectral_analysis",
        manifest_field=None,
        entry_kind="controlled",
        invocation="controlled",
        default_version="1.0",
        description="按页面数据语义与选区发现的能谱分析动作。",
    ),
    ExtensionPointContractSpec(
        point_id=EXT_CALIBRATION_SOLVERS,
        owner_plugin_id="builtin.calibration",
        manifest_field=None,
        entry_kind="controlled",
        invocation="controlled",
        default_version="1.0",
        description="定标坐标求解器（返回候选坐标与依据，由宿主统一提交）。",
    ),
)

#: 清单 ``contributes`` 字段名 → 公共扩展点 ID（唯一权威映射）。
CONTRIBUTION_FIELD_TO_EXTENSION_POINT: Mapping[str, str] = {
    spec.manifest_field: spec.point_id
    for spec in PUBLIC_EXTENSION_POINT_SPECS
    if spec.manifest_field is not None
}

#: 公共扩展点 ID → 清单 ``contributes`` 字段名。
EXTENSION_POINT_TO_CONTRIBUTION_FIELD: Mapping[str, str] = {
    point_id: field_name
    for field_name, point_id in CONTRIBUTION_FIELD_TO_EXTENSION_POINT.items()
}

#: 官方公共扩展点 ID → 唯一授权定义者（随附插件 ID）。
OFFICIAL_EXTENSION_POINT_OWNERS: Mapping[str, str] = {
    spec.point_id: spec.owner_plugin_id
    for spec in PUBLIC_EXTENSION_POINT_SPECS
}

# --------------------------------------------------------------------------- 事件主题

EVENT_SHELL_THEME_CHANGED = "shell.theme_changed"
EVENT_SHELL_LANGUAGE_CHANGED = "shell.language_changed"
KERNEL_I18N_SERVICE = "kernel.i18n"


class ILanguageService(Protocol):
    """Read-only plugin view of the active UI and publication languages."""

    def current_language(self) -> str: ...
    def publication_language(self) -> str: ...
    def tr(self, source: str, *, scope: str = "", language: Optional[str] = None,
           **values: Any) -> str: ...


EVENT_WORKSPACE_SOURCE_CHANGED = "workspace.source_changed"
EVENT_WORKSPACE_PAGE_CREATED = "workspace.page_created"
EVENT_WORKSPACE_PAGE_UPDATED = "workspace.page_updated"
EVENT_WORKSPACE_PAGE_DELETED = "workspace.page_deleted"
EVENT_WORKSPACE_VIEW_OPENED = "workspace.view_opened"
EVENT_WORKSPACE_VIEW_CLOSED = "workspace.view_closed"
EVENT_WORKSPACE_FOCUS_CHANGED = "workspace.focus_changed"
EVENT_CANVAS_VOLUME_LOADED = "canvas.volume_loaded"
EVENT_CANVAS_VOLUME_TRANSITION = "canvas.volume_transition"
EVENT_CANVAS_VOLUME_MIGRATION = "canvas.volume_migration"
EVENT_CANVAS_TOOL_CHANGED = "canvas.tool_changed"

#: 数据服务登记或卸载数据源。载荷为 SourceRecord 的字段字典（source_id、display_name、
#: file_path、shape、dims、is_active、data_generation）；卸载时只带 source_id。
EVENT_DATA_SOURCE_LOADED = "data.source_loaded"
EVENT_DATA_SOURCE_UNLOADED = "data.source_unloaded"

#: 内核停用或热重载某个插件实例。载荷含 plugin_id、instance_token，
#: 停用另带 reason（deactivated / unloaded / crashed / replaced）。
#: 外壳据此刷新槽位，画布据此按 owner 清理叠加层与显示钩子。
EVENT_KERNEL_PLUGIN_DEACTIVATED = "kernel.plugin_deactivated"
EVENT_KERNEL_PLUGIN_RELOADED = "kernel.plugin_reloaded"

#: 内核激活某个插件实例（含核心提供者回退后的重新激活）。载荷含 plugin_id、
#: instance_token、provides_services（service_id 列表）。工作区据此在画布提供者
#: 重新激活后重新挂载已绑定的视图。
EVENT_KERNEL_PLUGIN_ACTIVATED = "kernel.plugin_activated"

#: 扩展点或受控贡献目录发生变更（定义、注销、贡献可用性变化）。
EVENT_KERNEL_EXTENSIONS_CHANGED = "kernel.extensions_changed"

#: 插件因必需依赖缺失/停用被联动暂停，或因依赖恢复而自动恢复。
EVENT_KERNEL_PLUGIN_SUSPENDED = "kernel.plugin_suspended"
EVENT_KERNEL_PLUGIN_RESUMED = "kernel.plugin_resumed"

#: 旧版 2.x 插件的布局参考值。宿主按资源余量决定是否接受新视图。
MAX_VIEWS = 6


# --------------------------------------------------------------------------- 工作区数据模型


@dataclass(frozen=True)
class SourceRecord:
    """一个数据源会话。"""

    source_id: str
    display_name: str
    file_path: Optional[str]
    shape: Tuple[int, ...]
    dims: Tuple[str, ...]
    is_active: bool
    data_generation: int


@dataclass(frozen=True)
class PageRecord:
    """页面树里的一条页面记录。``page_kind`` 必须在 ``ext.page_types`` 注册。"""

    page_id: str
    source_id: Optional[str]
    parent_page_id: Optional[str]
    page_kind: str
    owner_plugin_id: str
    title: str
    is_custom_title: bool = False
    state_version: int = 1
    provenance: Mapping[str, Any] = field(default_factory=dict)
    created_at: float = 0.0


class ViewState(str, Enum):
    """视图槽位状态。"""

    BOUND = "bound"
    EMPTY = "empty"


@dataclass(frozen=True)
class ViewRecord:
    """动态视图网格里的一个视口。"""

    view_id: str
    slot_index: int
    view_state: ViewState
    page_id: Optional[str] = None
    source_id: Optional[str] = None
    is_focused: bool = False
    is_zoomed: bool = False


@dataclass(frozen=True)
class WorkspaceReceipt:
    """工作区操作的结构化回执。

    ``page_registered`` / ``view_opened`` / ``focused`` 必须分别给出，
    登记结果页与打开新视图绝不混为一谈。
    """

    ok: bool
    code: str
    message: str
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    view_id: Optional[str] = None
    page_registered: bool = False
    view_opened: bool = False
    focused: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "source_id": self.source_id,
            "page_id": self.page_id,
            "view_id": self.view_id,
            "page_registered": self.page_registered,
            "view_opened": self.view_opened,
            "focused": self.focused,
        }


# --------------------------------------------------------------------------- 服务协议


class IWorkspaceService(Protocol):
    """``core.workspace``：数据源会话、页面树、视图网格与两级空白视图。

    自 2.3.0 起按需扩容。调用方依据操作回执判断结果，不按 ``MAX_VIEWS`` 预判。
    ``close_view`` 只关视口不删页面。
    ``delete_page`` 级联删除子页、保护主页并清理对应打开视图。
    严禁出现按业务 ``page_kind`` 硬编码的分支。
    """

    def open_empty_view(self, *, activate: bool = True) -> WorkspaceReceipt:
        """Level 1：新增未绑定页面的空视图槽。

        不向页面树插入节点，不参与配方保存与导出。资源不足时返回
        ``view_limit`` 且绝不覆盖已有视图。
        """

    def attach_page_to_view(self, view_id: str, page_id: str, *, activate: bool = True) -> WorkspaceReceipt:
        ...

    def duplicate_page(
        self,
        page_id: Optional[str] = None,
        *,
        open_view: bool = True,
        activate: bool = True,
        title: Optional[str] = None,
        fail_on_view_limit: bool = False,
    ) -> WorkspaceReceipt:
        """复制出独立页面（独立参数与显示状态，共享只读原始数据体）。

        省略 ``page_id`` 时取当前聚焦视口绑定的页面；聚焦视口为空槽或无页面时
        返回 ``no_source_page``。``open_view=True`` 且资源不足时，默认仍保留已登记
        副本并返回 ``page_registered=True, view_opened=False, code="view_limit"``。
        ``fail_on_view_limit=True`` 时改为预检拒绝。
        """

    def create_page(
        self,
        page_kind: str,
        *,
        source_id: Optional[str] = None,
        parent_page_id: Optional[str] = None,
        params: Optional[Mapping[str, Any]] = None,
        title: str = "",
        open_view: bool = False,
        activate: bool = False,
        target_view_id: Optional[str] = None,
    ) -> WorkspaceReceipt:
        """通用建页。``page_kind`` 必须已注册于 ``ext.page_types``。

        ``activate=False`` 时只在页面树或后台指定槽登记，绝不抢走用户当前焦点视图。
        """

    def list_sources(self) -> Sequence[SourceRecord]:
        ...

    def active_source_id(self) -> Optional[str]:
        ...

    def switch_source(self, source_id: str) -> WorkspaceReceipt:
        ...

    def list_pages(self, source_id: Optional[str] = None) -> Sequence[PageRecord]:
        ...

    def get_page(self, page_id: str) -> Optional[PageRecord]:
        ...

    def describe_page_semantics(self, page_id: str) -> Optional[Dict[str, Any]]:
        """页型、轴语义及可用能力。目标不存在时返回 None。"""

    def rename_page(self, page_id: str, title: str) -> WorkspaceReceipt:
        ...

    def update_page_params(
        self,
        page_id: str,
        params: Mapping[str, Any],
        *,
        recompute: bool = True,
        expected_params_revision: Optional[int] = None,
    ) -> WorkspaceReceipt:
        """合并更新页面参数（写入 ``PageRecord.provenance["params"]``）并发布 ``workspace.page_updated``。

        插件用它把自己的页面状态（显示态、区间、裁剪链、局部增强状态等）写回页面记录；
        ``recompute=True`` 时画布按 ``workspace.page_updated`` 重算渲染模型。
        提交前可核对 provenance.get("params_revision", 0)，冲突零写入。
        缺页返回 ``page_not_found``，实例已停用返回 ``stale_instance``。
        """

    def delete_page(self, page_id: str) -> WorkspaceReceipt:
        ...

    def list_views(self) -> Sequence[ViewRecord]:
        ...

    def active_view(self) -> Optional[ViewRecord]:
        ...

    def resolve_return_3d_page(self, page_id: str) -> Optional[str]:
        """解析该页面可返回的 3D 来源页 ID（切片页「返回 3D」用）；无有效来源时返回 None。

        仅返回有效的三维来源页（未切片的三维主页或三维渲染面页面）；
        显式 ``3d_source_page_id`` / ``source_3d`` 优先于直接 ``source_page_id``。
        """

    def reorder_page(
        self, dragged_page_id: str, reference_page_id: str, *, before: bool = True
    ) -> WorkspaceReceipt:
        """同父页面之间拖拽排序（仅供当前 ``core.shell`` 提供者经服务代理调用）。"""

    def active_page(self) -> Optional[PageRecord]:
        ...

    def open_page_in_new_view(self, page_id: str, *, activate: bool = True) -> WorkspaceReceipt:
        ...

    def activate_view(self, view_id: str) -> WorkspaceReceipt:
        ...

    def activate_page(self, page_id: str) -> WorkspaceReceipt:
        ...

    def swap_views(self, view_a: str, view_b: str) -> WorkspaceReceipt:
        ...

    def close_view(self, view_id: str) -> WorkspaceReceipt:
        ...

    def set_view_zoomed(self, view_id: str, zoomed: bool) -> WorkspaceReceipt:
        ...

    def health_check(self) -> bool:
        """启动健康自检；内核要求全部核心服务返回 True 才算进入健康态。"""


class IDataService(Protocol):
    """``core.data``：只读数据抓取与派生体登记。"""

    def list_sources(self) -> Sequence[SourceRecord]:
        """返回数据服务当前登记的只读数据源记录（仅供工作区提供者经服务代理调用）。"""

    def unload_source(self, source_id: str) -> "SourceReceipt":
        """卸载数据源并回收其会话状态（仅供工作区提供者经服务代理调用）。"""

    def file_dialog_filters(self) -> str: ...

    def probe_file(self, path: str) -> List[Dict[str, Any]]: ...

    def list_datasets(self, path: str, *, reader_id: Optional[str] = None) -> Dict[str, Any]: ...

    def load_datasets(
        self, path: str, *, reader_id: Optional[str] = None,
        dataset_keys: Optional[Sequence[str]] = None,
        reader_params: Optional[Mapping[str, Any]] = None,
        activate_first: bool = True, auto_open: bool = False, cancel: Any = None,
    ) -> Dict[str, Any]:
        """登记成功的数据集并逐组报告结果。"""

    def source_provenance(self, source_id: Optional[str] = None) -> Optional[Dict[str, Any]]: ...

    def reopen_source_from_provenance(
        self, provenance: Mapping[str, Any], *, activate: bool = False, auto_open: bool = False,
    ) -> "SourceReceipt":
        """只在来源身份和读取条件一致时复用。"""

    def capture_view_data(
        self,
        view_id: Optional[str] = None,
        page_id: Optional[str] = None,
        *,
        scope: "DataScopeLiteral" = "displayed_current",
        include_source_transforms: bool = True,
    ) -> "DataSnapshot":
        """按口径抓取只读快照。原始强度永远只读。

        数据服务在返回前按注册顺序应用 ``ext.source_transforms`` 贡献的源级共享变换
        （如去噪），并把已应用的变换 ID 记入快照元数据。

        整源请求 ``scope="source_raw", include_source_transforms=False`` 跳过源级变换。
        页面请求按页型读取派生值，不能用整源或当前焦点替代。
        ``metadata["array_axis_order"]`` 按数组维给出对应的 axes 下标。
        源级变换自身的计算输入必须取原始体，否则「改参数后重新应用」会把上一次
        已提交结果当输入，造成二次变换（§8 第 33 条）。
        """

    def list_axes(self, source_id: str) -> Sequence["AxisSpec"]:
        ...

    def drawing_ratio(self, source_id: Optional[str] = None) -> Any:
        """该数据源当前的绘制比例（``bandscope.core.drawing_ratio.DrawingRatio``）。

        显示控件与画布需要按绘制比例判断旋转是否允许、以及 3D 显示通道的 spacing；
        该方法在第 4 阶段加入契约（此前跨插件调用会被内核服务代理拒绝）。
        """

    def default_drawing_ratio(self, source_id: Optional[str] = None) -> Any:
        """按坐标与单位解析出的默认绘制比例（未设置时与 ``drawing_ratio`` 一致）。"""

    # 分块读取由快照自身提供：`DataSnapshot.blocks(axis, size=..., overlap=..., cancel=...)`，
    # 沿扫描轴 ``T`` 永不切分。

    def register_derived_volume(
        self, result: "NumericVolumeResult", *, activate: bool = False
    ) -> "SourceReceipt":
        """原子写临时 NPZ → 重开核对 → 不覆盖提交 → 打开为独立数据源。"""

    def health_check(self) -> bool:
        """启动健康自检。"""


class IComputeService(Protocol):
    """``core.compute``：后台任务、取消、进度与资源预算。"""

    def submit_task(
        self,
        fn: Any,
        *,
        inputs: Mapping[str, Any],
        params: Mapping[str, Any],
        title: str = "",
        owner_plugin_id: str,
        data_generation: int,
        timeout: float = 60.0,
        heavy: bool = False,
        on_finished: Optional[Any] = None,
    ) -> "TaskHandle":
        """以自身插件 ID 提交。params['__involved_plugins__'] 可列参与插件 ID
        或已解析的受控贡献句柄，后者将结果有效性绑定到具体实例。
        无源页可在 params['__sourceless_page_id__'] 指定与 inputs['snapshot']
        一致的非空页 ID，来源必须为空且两处代次均为 0。提交前仍须核对页修订。
        """
        ...

    def active_backend(self) -> str:
        ...

    def is_cuda_available(self) -> bool:
        ...

    def health_check(self) -> bool:
        """启动健康自检。"""


class ICanvasService(Protocol):
    """``core.canvas``：渲染面、2D/3D 输入路由、相机仲裁与叠加层引擎。"""

    def acquire_overlay_layer(
        self, view_id: str, layer_id: str, *, z_order: int = 50
    ) -> "OverlayLayerHandle":
        ...

    def map_2d_viewport_to_data(
        self, view_id: str, vx: float, vy: float
    ) -> Optional[Tuple[float, float]]:
        ...

    def map_2d_data_to_viewport(
        self, view_id: str, x: float, y: float
    ) -> Optional[Tuple[float, float]]:
        ...

    def pick_3d_ray(self, view_id: str, vx: float, vy: float) -> "RaySegment3D":
        ...

    def sample_volume_along_ray(
        self,
        view_id: str,
        ray: "RaySegment3D",
        *,
        samples: int = 256,
        scope: "DataScopeLiteral" = "displayed_current",
    ) -> "RayProfile3D":
        ...

    def map_3d_world_to_data(
        self, view_id: str, xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        ...

    def map_3d_data_to_world(
        self, view_id: str, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        ...

    def map_3d_world_to_display(
        self, view_id: str, xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        ...

    def activate_tool(self, view_id: str, tool_id: str) -> bool:
        """激活已注册的原图工具；同互斥组的旧工具自动被抢占。"""

    def deactivate_tool(self, view_id: str, *, reason: str) -> None:
        ...

    def active_tool(self, view_id: str) -> Optional["CanvasTool"]:
        ...

    def viewport_snapshot(self, view_id: str) -> Optional[Dict[str, Any]]:
        """指定视图的只读视口信息。此操作不授予控制其他页面倍率的权限。"""

    def attach_view(self, view_id: str, page: "PageRecord", parent_widget: Any) -> "PageViewController":
        """为视图挂载渲染面：按 ``ext.page_types`` 解析页型并宿主其视图控制器。

        ``parent_widget`` 为宿主传入的父控件（QWidget 或等价物）。
        """

    def detach_view(self, view_id: str, *, reason: str = "") -> None:
        """卸载渲染面，强制取消活动工具并清理该视图上的全部叠加层。"""

    def set_view_focused(self, view_id: str, focused: bool) -> None:
        ...

    def request_refresh(
        self,
        view_id: str,
        *,
        cause: str,
        quality: str = "exact",
        page_id: Optional[str] = None,
        source_id: Optional[str] = None,
        display_only: bool = False,
    ) -> None:
        """请求刷新该视图（1.x 业务功能恢复任务第 2 阶段刷新契约）。

        ``quality="preview"`` 合并同一视图的连续请求（只保留最新）并走低开销路径；
        ``quality="exact"`` 作废该视图待处理的预览并按最终参数精确刷新一次；
        ``display_only=True`` 时不得重新取数、不得重算数据；
        过期结果（视图已关闭、页面或数据源已切换、已有更新代数）一律丢弃。
        """

    def reset_view_camera(self, view_id: str) -> None:
        """把该视图相机重置为默认等轴视角并重新取景（1.x「重置视角」）。"""

    def toggle_slice_locator(self, view_id: str) -> bool:
        """切换该视图切片定位器的收起/展开状态，返回切换后的展开状态。"""

    def slice_locator_toggle_hit(self, view_id: str, vx: float, vy: float) -> bool:
        """命中测试定位器的收起/展开按钮；命中并已处理时返回 True。"""

    def attached_views(self) -> Sequence[str]:
        ...

    def capture_view_snapshot(self, view_id: str) -> Optional["DataSnapshot"]:
        """返回该视图当前正在呈现的只读快照。

        已包含页型提供者算出的结果（裁剪链、派生页积分、显示元数据），
        是原图交互工具构建坐标上下文的唯一权威来源；视图未挂载或未渲染时返回 None。
        """

    def refresh_view(self, view_id: str) -> None:
        """请求画布重算并重绘该视图。

        用于页面参数之外的显示状态变化（例如源级旋转、区间或相机）；
        页面参数本身的变化走 ``workspace.page_updated``，无需单独调用。
        """

    def subscribe_refresh_status(
        self,
        view_id: str,
        on_status: Callable[[str, str], None],
        on_failed: Optional[Callable[[Any, str], None]] = None,
    ) -> Optional["Disposable"]:
        """订阅指定视图刷新协调器的状态阶段与失败信号，返回取消订阅句柄。

        仅当前 ``core.shell`` 提供者可经服务代理调用；视图未挂载时返回 None。
        回调签名：``on_status(phase, backend)``、``on_failed(request, message)``。
        """

    def set_volume_event_point_limit(self, plugin_id: str, count: Optional[int]) -> None:
        """登记某插件请求的体数据事件抽样目标点数（仅可为调用方自身登记）。"""

    def clear_volume_event_point_limit(self, plugin_id: str) -> None:
        """清除某插件的体数据事件抽样点数请求（仅可清除调用方自身登记）。"""

    def health_check(self) -> bool:
        """启动健康自检。"""


class IPersistenceService(Protocol):
    """``core.persistence``：配方 Schema 8 存取与缺失插件无损占位。"""

    def schema_version(self) -> int:
        ...

    def save_recipe(self, target_path: Optional[str] = None) -> "PersistenceReceipt":
        """``view_state == "empty"`` 的视口不写入配方页面列表。"""

    def load_recipe(self, source_path: str) -> "PersistenceReceipt":
        ...

    def restored_publication(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        """Read the publication options associated with a restored page."""
        ...

    def capture_page_state(self, page_id: str) -> "PageStateEnvelope":
        ...

    def restore_page_state(self, envelope: "PageStateEnvelope") -> WorkspaceReceipt:
        ...

    def build_view_recipe(
        self, page_id: Optional[str] = None, *, publication: Optional[Mapping[str, Any]] = None
    ) -> Dict[str, Any]:
        """为导出快照构建**同一时刻**的单图复现文档。

        只包含目标页及其祖先链、当前相机 / 显示 / 区间 / 标题 / 处理链 / 结果与环境去噪，
        并可附带出版草稿；不写入原始数据的本机路径。导出插件据此实现「图片与复现文件成对写出」。
        """

    def capture_view_recipe(
        self, page_id: Optional[str] = None, *, publication: Optional[Mapping[str, Any]] = None
    ) -> Dict[str, Any]:
        """``build_view_recipe`` 的别名（历史命名兼容）。"""

    def health_check(self) -> bool:
        """启动健康自检。"""


class IExportService(Protocol):
    """``core.export``：按页型声明的导出格式写出文件。"""

    def list_formats(self, page_id: str) -> Sequence[str]:
        ...

    def describe_formats(self, page_id: str) -> Sequence[Mapping[str, Any]]: ...

    def pre_export_summary(
        self, page_id: str, format_id: str, *, scope: Optional[str] = None,
    ) -> Dict[str, Any]: ...

    def export_page(
        self,
        page_id: str,
        format_id: str,
        target_path: str,
        *,
        overwrite: bool = False,
        scope: Optional[str] = None,
        allow_skip_missing: bool = False,
    ) -> "ExportReceipt":
        """不支持的格式返回 ``unsupported_format``，零静默降级。"""

    def health_check(self) -> bool:
        """启动健康自检。"""


class IAgentService(Protocol):
    """``core.agent``：动态工具目录、契约自省与离屏自测入口。

    会话级接口由 ``builtin.agent`` 自身经 ``ext.agent_tools`` 与界面贡献暴露，
    不属于内核必须托管的最小面。
    """

    def list_tools(self) -> Sequence["AgentToolContribution"]:
        ...

    def inspect_plugin_contracts(self, topic: str = "") -> str:
        ...

    def test_plugin_interaction(self, project_id: str, *, timeout: float = 45.0) -> "SelfTestReport":
        ...

    def authorization_level(self) -> str:
        ...

    def health_check(self) -> bool:
        """启动健康自检。"""


class IUpdateService(Protocol):
    """``core.updates``：更新源与官方插件目录。缺失时降级为无在线更新。"""

    def current_source(self) -> str:
        ...

    def available_sources(self) -> Sequence[str]:
        ...

    def check_for_update(self) -> Mapping[str, Any]:
        ...

    def fetch_official_catalog(self) -> Mapping[str, Any]:
        ...

    def download_official_package(
        self,
        entry: Mapping[str, Any],
        *,
        target_dir: str = "",
    ) -> Mapping[str, Any]:
        """下载官方目录条目引用的插件包与签名 sidecar 到本地目录，并核对 SHA-256 与签名。

        CCR-3（Wave 5）：2.0 的「从官方目录安装」需要先把包落盘再交给内核插件管理服务；
        下载与校验归 ``core.updates``，安装归 ``kernel.plugin_admin``。

        返回 ``{"ok": bool, "code": str, "message": str, "path": str, "signature_path": str}``；
        下载失败、摘要不符或验签失败时 ``ok=False``，且不留下可安装的半成品。
        """
        ...

    def health_check(self) -> bool:
        """启动健康自检。"""
