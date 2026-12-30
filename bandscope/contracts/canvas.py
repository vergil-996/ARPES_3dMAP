# -*- coding: utf-8 -*-
"""画布渲染、2D/3D 原图交互与声明式叠加层契约。

纯数据模块：零 Qt/VTK 导入，导入无副作用。所有内置工具（裁剪、框选、局部增强框、
2D 路径切片、切片定位器）与外部插件都运行在同一套接口之上。

坐标约定：
- 2D：``PointerEvent2D.data_xy`` 已自动换算 E 轴翻转与 Z 轴旋转后的物理数据坐标；
  ``pixel_tolerance_data`` 给出 0.5 逻辑像素对应的数据容差。
- 3D：``RaySegment3D`` 同时给出世界、体素与物理三套坐标；沿线采样用
  ``ICanvasService.sample_volume_along_ray``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Union,
)

import numpy as np

from bandscope.contracts.data import DataScope

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查，运行期不导入
    from bandscope.contracts.compute import CancelToken
    from bandscope.contracts.data import DataSnapshot
    from bandscope.contracts.persistence import ExportPayload
    from bandscope.contracts.plugin import PluginContext
    from bandscope.contracts.services import IDataService, PageRecord


class EventAction(str, Enum):
    """工具对一次指针事件的处置。"""

    #: 工具消费本事件，阻止相机旋转/平移/缩放或下层默认处理。
    CONSUME = "consume"
    #: 放行给画布默认相机手势（旋转、滚轮缩放、右键菜单等）。
    PASS_THROUGH = "pass_through"


#: 指针事件阶段。
PointerPhase = Literal["press", "move", "release", "double_click", "wheel", "cancel"]

#: 指针按键。
PointerButton = Literal["left", "right", "middle", "none"]

#: 3D 视图当前显示口径。
DisplayScope = Literal["single_frame", "time_interval_sum", "static_3d"]

#: 默认工具互斥组：裁剪、框选、路径选点、局部增强拖动与外部自定义原图工具。
DEFAULT_EXCLUSIVITY_GROUP = "pointer_tool"


@dataclass(frozen=True)
class PointerEvent2D:
    """2D 原图上的一次指针事件。"""

    view_id: str
    page_id: str
    phase: PointerPhase
    button: PointerButton
    modifiers: FrozenSet[str]
    viewport_xy: Tuple[float, float]
    data_xy: Optional[Tuple[float, float]]
    in_axes: bool
    pixel_tolerance_data: Tuple[float, float]
    hit_overlay_id: Optional[str] = None
    hit_handle_id: Optional[str] = None
    wheel_delta: float = 0.0


@dataclass(frozen=True)
class RaySegment3D:
    """穿过当前半透明三维体的数据射线与交线段。"""

    origin_world: Tuple[float, float, float]
    direction_world: Tuple[float, float, float]
    entry_world: Optional[Tuple[float, float, float]] = None
    exit_world: Optional[Tuple[float, float, float]] = None
    entry_voxel: Optional[Tuple[float, float, float]] = None
    exit_voxel: Optional[Tuple[float, float, float]] = None
    entry_data: Optional[Tuple[float, float, float]] = None
    exit_data: Optional[Tuple[float, float, float]] = None


@dataclass(frozen=True)
class PointerEvent3D:
    """3D 原图上的一次指针事件。"""

    view_id: str
    page_id: str
    phase: PointerPhase
    button: PointerButton
    modifiers: FrozenSet[str]
    viewport_xy: Tuple[float, float]
    ray: RaySegment3D
    hit_overlay_id: Optional[str] = None
    hit_handle_id: Optional[str] = None
    hit_world_xyz: Optional[Tuple[float, float, float]] = None
    #: 显式区分单帧显示、时间区间求和与静态三维。
    display_scope: DisplayScope = "static_3d"
    frame_index: Optional[int] = None
    time_interval: Optional[Tuple[float, float]] = None
    wheel_delta: float = 0.0


@dataclass(frozen=True)
class RayProfile3D:
    """沿射线穿过当前显示体的采样剖面。"""

    view_id: str
    sample_count: int
    world_xyz: np.ndarray
    voxel_ijk: np.ndarray
    data_xyz: np.ndarray
    intensity: np.ndarray
    scope: DataScope
    frame_index: Optional[int] = None
    time_interval: Optional[Tuple[float, float]] = None


@dataclass(frozen=True)
class OverlayStyle:
    """2D/3D 叠加层图元的公共样式。"""

    color: str = "#ff8a00"
    alpha: float = 1.0
    line_width: float = 1.5
    line_style: str = "solid"
    fill: bool = False
    z_order: int = 50
    visible: bool = True
    label: str = ""
    outline_color: str = ""
    square_handle: bool = False
    dim_volume: bool = False


# --------------------------------------------------------------------------- 2D 原语


@dataclass(frozen=True)
class Point2D:
    id: str
    data_xy: Tuple[float, float]
    style: OverlayStyle = field(default_factory=OverlayStyle)
    hit_radius_px: float = 6.0


@dataclass(frozen=True)
class Handle2D:
    """可拖动手柄。``hit_id`` 命中后由 ``PointerEvent2D.hit_handle_id`` 回传。"""

    hit_id: str
    data_xy: Tuple[float, float]
    hit_radius_px: float = 8.0
    cursor: str = "size_all"
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Polyline2D:
    id: str
    points: Tuple[Tuple[float, float], ...]
    closed: bool = False
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Polygon2D:
    id: str
    points: Tuple[Tuple[float, float], ...]
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Rect2D:
    id: str
    x0: float
    y0: float
    x1: float
    y1: float
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Line2D:
    id: str
    start: Tuple[float, float]
    end: Tuple[float, float]
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Text2D:
    id: str
    data_xy: Tuple[float, float]
    text: str
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class CurveOverlay2D:
    id: str
    x: np.ndarray
    y: np.ndarray
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class ImageOverlay2D:
    id: str
    array: np.ndarray
    extent: Tuple[float, float, float, float]
    style: OverlayStyle = field(default_factory=OverlayStyle)


# --------------------------------------------------------------------------- 3D 原语


@dataclass(frozen=True)
class Point3D:
    id: str
    data_xyz: Tuple[float, float, float]
    style: OverlayStyle = field(default_factory=OverlayStyle)
    hit_radius_px: float = 6.0


@dataclass(frozen=True)
class Handle3D:
    """三维可拖动手柄。"""

    hit_id: str
    data_xyz: Tuple[float, float, float]
    radius_px: float = 8.0
    cursor: str = "size_all"
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Polyline3D:
    id: str
    points: Tuple[Tuple[float, float, float], ...]
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Box3D:
    """三维交互盒。``bounds_data`` 为 ``((x0, x1), (y0, y1), (E0, E1))``。"""

    hit_id: str
    bounds_data: Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]
    selectable_faces: bool = True
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Plane3D:
    id: str
    origin: Tuple[float, float, float]
    normal: Tuple[float, float, float]
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class Label3D:
    id: str
    data_xyz: Tuple[float, float, float]
    text: str
    style: OverlayStyle = field(default_factory=OverlayStyle)


@dataclass(frozen=True)
class ParticleCloud3D:
    """逐体素粒子云，承接体素蜂群入场、裁剪退场吸回与双视图定向迁移的揭示通道。"""

    id: str
    positions: np.ndarray
    landing: Optional[np.ndarray] = None
    scalars: Optional[np.ndarray] = None
    alpha: Optional[np.ndarray] = None
    size: float = 4.0
    shape: str = "point"
    style: OverlayStyle = field(default_factory=OverlayStyle)


OverlaySpec2D = Union[
    Point2D,
    Handle2D,
    Polyline2D,
    Polygon2D,
    Rect2D,
    Line2D,
    Text2D,
    CurveOverlay2D,
    ImageOverlay2D,
]

OverlaySpec3D = Union[
    Point3D,
    Handle3D,
    Polyline3D,
    Box3D,
    Plane3D,
    Label3D,
    ParticleCloud3D,
]

OverlaySpec = Union[OverlaySpec2D, OverlaySpec3D]


# --------------------------------------------------------------------------- 协议


class OverlayLayerHandle(Protocol):
    """按 ``(view_id, owner_plugin_id, layer_id)`` 严格隔离的叠加层句柄。

    插件停用、重载或抛错时，画布服务按 ``owner_plugin_id`` 自动摘除该插件在
    全部视图上的所有叠加层并补刷一帧，绝不留幽灵线条或幽灵盒子。
    """

    layer_id: str
    view_id: str
    owner_plugin_id: str

    def set_items(self, items: Sequence[OverlaySpec]) -> None:
        ...

    def add(self, item: OverlaySpec) -> None:
        ...

    def remove(self, item_id: str) -> None:
        ...

    def clear(self) -> None:
        ...

    def items(self) -> Sequence[OverlaySpec]:
        ...

    def release(self) -> None:
        ...


class CanvasTool(Protocol):
    """2D/3D 原图交互工具。"""

    tool_id: str
    exclusivity_group: str

    def on_activate(self, view_id: str) -> None:
        ...

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        """``reason`` 取值：``preempted``、``esc``、``view_closed``、
        ``page_switched``、``plugin_unloaded``、``rotation_preview`` 等。
        工具必须立即释放指针捕获并清理临时草稿图形，但不得破坏已提交的持久叠加层。
        """

    def on_pointer_event(self, event: Union[PointerEvent2D, PointerEvent3D]) -> EventAction:
        ...


class CanvasToolProvider(Protocol):
    """``ext.canvas_tools`` 扩展点的贡献项。"""

    tool_id: str
    title: str
    tool: CanvasTool
    #: 工具在悬浮工具条上的锚点 ID（如 ``anchor:tool.crop``），由插件自行贡献 UI。
    anchor_id: Optional[str]


class CurveZoomReader(Protocol):
    """可选的宿主回读接口。requested/effective 为 (x,y)，window 为 (x0,x1,y0,y1)。"""

    def curve_zoom_snapshot(self) -> Mapping[str, Any]:
        """未就绪时 available=False。可附带 baseline、aspect_ratio。"""
        ...


class CurveZoomWriter(Protocol):
    def set_curve_zoom_ratio(self, ratio_x: float, ratio_y: float) -> bool:
        """接受请求后由宿主回读实际视窗。"""
        ...


class CurveZoomReset(Protocol):
    def reset_curve_zoom(self) -> bool: ...


class CurveZoomNotifier(Protocol):
    def set_curve_zoom_listener(
        self, listener: Optional[Callable[[Mapping[str, Any]], None]]
    ) -> None:
        """首帧、清空及变化后推送，传 None 解绑。"""
        ...


class PageViewController(Protocol):
    """自定义页视图控制器。

    ``widget()`` 返回的控件由画布与工作区装入 ViewGrid 视口，绘制圆角与聚焦描边，
    转发主题切换，并在热重载时调用 ``export_view_state()`` / ``restore_view_state()``、
    关闭或停用插件时调用 ``dispose()``。

    可选钩子（画布服务按 ``hasattr`` 探测，未实现即跳过）：
    ``on_theme_changed(theme)``、``on_view_focus_changed(focused)``、
    ``on_page_updated(page)``。

    自定义页工具通道（同样按 ``hasattr`` 逐个探测，全部可选；未实现时该页保持
    原有行为，不接收叠加层、不映射坐标、不转发指针与 Esc）：
    - ``set_overlay_items(items)``：接收当前视图聚合后的 2D 叠加层原语序列
      （按图层 ``z_order`` 与插入顺序排列，覆盖 ``OverlaySpec2D`` 各族）；传空
      序列即清空。画布服务在图层增删改、插件停用摘除叠加层时调用；视图关闭时
      由画布服务调用控制器的 ``dispose()``，实现方据此重绘或清理自身画布上的叠加层。
    - ``map_viewport_to_data(vx, vy)`` / ``map_data_to_viewport(x, y)``：
      把控件视口逻辑像素坐标（与 ``PointerEvent2D.viewport_xy`` 同口径，相对
      控制器绘图控件）与数据坐标互转；视口在坐标轴外时前者返回 ``None``。
      可选补充 ``pixel_tolerance_data(vx, vy)``（0.5 逻辑像素对应的数据容差，
      缺省按 ``(0.0, 0.0)``）与 ``map_viewport_to_data_unconstrained(vx, vy)``
      （轴外仍返回数据坐标，用于拖拽手柄移出坐标轴时的续拖）。
    - ``set_pointer_sink(dispatch, escape)``：画布服务在挂载该页后注入回调。
      控制器在自身控件收到鼠标事件时调用
      ``dispatch(phase, button, modifiers, viewport_xy, wheel_delta=0.0)``，
      由服务映射数据坐标、判定叠加层与手柄命中、路由给当前工具，并返回
      ``EventAction``（把手势是否被消费回传给控制器）；收到 Esc 时调用
      ``escape()``，交由服务执行两级退出并返回是否已消费。
    """

    def widget(self) -> Any:
        """返回该页自己的界面控件（QWidget 或等价物）。"""

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        ...

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        ...

    def dispose(self) -> None:
        ...


@dataclass(frozen=True)
class PageCapabilitySpec:
    """页面类型声明的数据语义、轴角色与外部消费/导出能力。"""

    data_kinds: Tuple[str, ...] = ()
    axis_roles: Tuple[str, ...] = ()
    supports_selection: bool = False
    export_scopes: Tuple[str, ...] = ("displayed_current", "page_raw")
    allow_external_exporters: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "data_kinds": list(self.data_kinds),
            "axis_roles": list(self.axis_roles),
            "supports_selection": bool(self.supports_selection),
            "export_scopes": list(self.export_scopes),
            "allow_external_exporters": bool(self.allow_external_exporters),
        }


class PageTypeProvider(Protocol):
    """``ext.page_types`` 扩展点的贡献项：一种可持久化的页面类型。"""

    page_kind: str
    display_name: str
    #: False 允许无数据来源页（如插件自定义空白画布）。
    requires_source: bool
    can_duplicate: bool
    #: 取值 ``"1d"``、``"2d"``、``"3d"``、``"custom_widget"``。
    surface_kind: Literal["1d", "2d", "3d", "custom_widget"]

    def surface_kind_for(
        self, page: "PageRecord"
    ) -> Optional[Literal["1d", "2d", "3d", "custom_widget"]]:
        """可选：按页面解析渲染面类型。

        同一页型在不同参数下可能需要不同渲染面（例如由 3D 来源创建的二阶导页是 3D 面）。
        宿主在存在该方法时优先采用其返回值；未实现或返回 ``None`` 时回退到静态
        ``surface_kind``。
        """
        ...
    #: 该页型显式声明支持的导出格式 ID；不支持时导出必须返回 ``unsupported_format``。
    export_formats: Sequence[str]

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: "PluginContext") -> Dict[str, Any]:
        ...

    def compute_render_model(self, page: "PageRecord", data: "IDataService", cancel: "CancelToken") -> Any:
        ...

    def create_view_controller(
        self, view_id: str, page: "PageRecord", parent_widget: Any, ctx: "PluginContext"
    ) -> PageViewController:
        """`parent_widget` 为宿主传入的 QWidget 父控件。

        契约层除 `ui.py` 外不得导入 PyQt5，因此这里保留 `Any`；实现方按 QWidget 处理。
        """

    def serialize_page(self, page: "PageRecord") -> Dict[str, Any]:
        ...

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        ...

    def export_payload(self, page: "PageRecord", format_id: str, data: "IDataService") -> "ExportPayload":
        ...


class VolumeDisplayHook(Protocol):
    """``ext.volume_display_hooks`` 扩展点：沿能量轴的不透明度倍率。

    只读接收能量轴与显示范围，不改原始强度与数值导出。
    """

    hook_id: str

    def energy_opacity_multiplier(
        self, energy_values: np.ndarray, display_range: Tuple[float, float]
    ) -> np.ndarray:
        ...

    def energy_opacity_multiplier_for(
        self,
        energy_values: np.ndarray,
        display_range: Tuple[float, float],
        *,
        page_id: str = "",
        view_id: str = "",
        axis: Optional[Mapping[str, Any]] = None,
    ) -> Optional[np.ndarray]:
        """可选：带页面 / 视图 / 能量轴元数据（单位、标签、来源、ROI）的倍率。

        多视图下不同页面可能拥有相同的能量轴，只凭 ``(energy_values, display_range)``
        无法区分；实现该方法后宿主优先采用其返回值（返回 ``None`` 表示不介入），
        未实现时回退到 ``energy_opacity_multiplier``。
        """
        ...


class CanvasTestSurface(Protocol):
    """离屏自测用的画布测试面公共接口。

    内核的离屏自测宿主不得导入 `bandscope/builtin/*`，因此 2D/3D 测试面由
    `builtin.canvas` 经 `ext.canvas_test_surfaces` 扩展点贡献，宿主按扩展点取用。
    3D 测试面禁止在 `offscreen` Qt 平台上嵌入原生 Win32 QVTK 窗口。
    """

    view_id: str

    def overlay_layer(self, layer_id: str, *, z_order: int = 50) -> OverlayLayerHandle:
        ...

    def overlays(self) -> Sequence[OverlaySpec]:
        ...

    def set_active_tool(self, tool: Optional[CanvasTool]) -> None:
        ...

    def cancel_active_tool(self, reason: str) -> None:
        ...

    def dispatch_pointer(self, event: Union[PointerEvent2D, PointerEvent3D]) -> EventAction:
        ...

    def close(self) -> None:
        ...


class OffscreenCanvas2DTestSurface(CanvasTestSurface, Protocol):
    """2D 离屏测试面：真实 `BandScopeFigureCanvas`（Matplotlib Agg）。"""

    def set_map(
        self,
        snapshot: "DataSnapshot",
        *,
        e_flipped: bool = False,
        z_rotated: bool = False,
    ) -> None:
        ...

    def map_viewport_to_data(self, vx: float, vy: float) -> Optional[Tuple[float, float]]:
        ...

    def map_data_to_viewport(self, x: float, y: float) -> Optional[Tuple[float, float]]:
        ...


class OffscreenCanvas3DTestSurface(CanvasTestSurface, Protocol):
    """3D 离屏测试面：纯数学射线/包围盒投影 + 叠加层状态机，不嵌入原生 QVTK。"""

    def set_volume(
        self,
        snapshot: "DataSnapshot",
        *,
        display_scope: DisplayScope = "static_3d",
        frame_index: Optional[int] = None,
        time_interval: Optional[Tuple[float, float]] = None,
    ) -> None:
        ...

    def pick_ray(self, viewport_xy: Tuple[float, float]) -> RaySegment3D:
        ...

    def sample_along_ray(self, ray: RaySegment3D, *, samples: int = 256) -> RayProfile3D:
        ...

    def map_world_to_data(
        self, xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        ...

    def map_data_to_world(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        ...

    def map_world_to_display(
        self, xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        ...


class CanvasTestSurfaceProvider(Protocol):
    """`ext.canvas_test_surfaces` 扩展点的贡献项。"""

    #: 取值 `"2d"` 或 `"3d"`。
    surface_kind: Literal["2d", "3d"]

    def create(self, *, view_id: str = "selftest-view") -> CanvasTestSurface:
        ...


class RefreshRequestingCanvas(Protocol):
    """画布刷新调度扩展面：`core.canvas`（`ICanvasService`）新增的
    `request_refresh` 声明（第 2 阶段刷新契约 §1）。

    说明：`ICanvasService` 协议本体位于 `bandscope/contracts/services.py`；
    本阶段分工只允许在 `contracts/canvas.py` 追加声明，不改既有协议。
    """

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
        ...


#: 画布服务强制取消活动工具并归还输入权的时机（供实现与测试引用）。
FORCED_CANCEL_REASONS: Tuple[str, ...] = (
    "esc",
    "page_switched",
    "view_closed",
    "view_unfocused",
    "rotation_preview",
    "axis_reset",
    "plugin_unloaded",
    "plugin_crashed",
    "preempted",
)
