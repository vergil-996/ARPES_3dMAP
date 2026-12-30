# -*- coding: utf-8 -*-
"""只读数据快照与结果数据结构。

纯数据模块：零 Qt/VTK 导入，导入无副作用。原始实验强度永远只读；所有快照都
显式区分「当前显示页数据（单帧或时间区间求和）」与「原始帧序列」。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, Literal, Mapping, Optional, Protocol, Sequence, Tuple

import numpy as np

from bandscope.contracts.errors import ContractError, ErrorCode

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from bandscope.contracts.compute import CancelToken, NumericBlock


class DataScope(str, Enum):
    """数据抓取口径。"""

    #: 当前视图正在呈现的数据状态：4D 单帧显示返回该帧三维体与帧元数据；
    #: 时间区间求和返回求和后的三维体与区间元数据；2D 切片返回含裁剪/旋转/去噪
    #: 语义的真实物理坐标二维数组。
    DISPLAYED_CURRENT = "displayed_current"
    #: 该页未经过显示映射（色阶/翻转）的原始物理数值，保留裁剪、时间区间与掩膜语义。
    PAGE_RAW = "page_raw"
    #: 所属数据源完整的 3D/4D 原始只读体（惰性分块持有）。
    SOURCE_RAW = "source_raw"


#: 数据抓取口径的字面量形态（`DataScope` 成员是同值字符串，可直接传入）。
DataScopeLiteral = Literal["displayed_current", "page_raw", "source_raw"]


class DataKind(str, Enum):
    """快照的数据形态。"""

    CURVE_1D = "1d"
    MAP_2D = "2d"
    VOLUME_3D = "3d"
    VOLUME_4D = "4d"


def as_readonly(array: np.ndarray) -> np.ndarray:
    """返回共享内存的只读视图，不改变调用方原数组的可写标志。"""
    view = np.asarray(array)
    if not view.flags.writeable:
        return view
    readonly = view.view()
    readonly.flags.writeable = False
    return readonly


class SourceTransformProvider(Protocol):
    """``ext.source_transforms`` 扩展点的贡献项：源级共享变换（如去噪）。

    数据服务在 ``capture_view_data`` 返回前按注册顺序应用；变换不得修改原始强度，
    只能返回新的只读快照。
    """

    transform_id: str

    def matches(self, source_id: str, data_generation: int) -> bool:
        ...

    def transform(self, snapshot: "DataSnapshot") -> "DataSnapshot":
        ...


class BlockSource(Protocol):
    """惰性分块数据源。沿扫描轴 ``T`` 永不切分。"""

    def blocks(
        self,
        axis: str,
        size: int,
        overlap: int = 0,
        cancel: Optional["CancelToken"] = None,
    ) -> Sequence["NumericBlock"]:
        ...


@dataclass(frozen=True)
class AxisSpec:
    """一条物理轴的完整描述。

    无单位时 ``unit == ""``，绝不擅自补 ``eV`` 或 ``Å⁻¹``。
    """

    role: str
    label: str
    unit: str
    values: np.ndarray
    is_monotonic: bool
    is_uniform: bool
    is_flipped_display: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", as_readonly(self.values))


@dataclass(frozen=True)
class ScanAxisSpec:
    """扫描轴（时间、温度、角度……）的描述。

    仅 ``scan_type == "time"`` 且缺单位时，按实验室约定转述为 ``"fs"``。
    """

    scan_type: str
    label: str
    unit: str
    values: np.ndarray
    is_monotonic: bool
    frame_count: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", as_readonly(self.values))


@dataclass(frozen=True)
class DataSnapshot:
    """一次只读数据抓取的结果。``array`` 与 ``mask`` 恒为只读视图。"""

    scope: DataScope
    kind: DataKind
    source_id: str
    array: np.ndarray
    axes: Tuple[AxisSpec, ...]
    data_generation: int
    page_id: Optional[str] = None
    view_id: Optional[str] = None
    scan: Optional[ScanAxisSpec] = None
    #: 4D 单帧显示时的当前帧索引。
    frame_index: Optional[int] = None
    #: 时间区间求和时的物理区间。
    time_interval: Optional[Tuple[float, float]] = None
    rotation_deg: float = 0.0
    e_flipped: bool = False
    z_rotated: bool = False
    mask: Optional[np.ndarray] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    #: 仅 ``source_raw`` 口径提供；其他口径为 None。
    block_source: Optional[BlockSource] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "array", as_readonly(self.array))
        if self.mask is not None:
            object.__setattr__(self, "mask", as_readonly(self.mask))
        # 旧切片提供者用 replace(snapshot, array=array.T)，连同旧维序一起复制。
        # 仅在原形状、原维序和两条坐标均能证实此次转置时更新，方阵不作猜测。
        meta = self.metadata or {}
        if self.kind is DataKind.MAP_2D and meta.get("slice") and len(self.axes) == 2:
            order = meta.get("array_axis_order")
            old_shape = meta.get("result_shape")
            if (isinstance(order, (tuple, list)) and tuple(order) in ((0, 1), (1, 0))
                    and all(type(i) is int for i in order) and isinstance(old_shape, (tuple, list))
                    and tuple(old_shape) == tuple(self.axes[i].values.size for i in order)
                    and self.array.shape != tuple(old_shape) and self.array.shape == tuple(reversed(old_shape))):
                layout = tuple(reversed(order))
                object.__setattr__(self, "metadata", {
                    **meta, "array_axis_order": layout, "result_shape": self.array.shape,
                    "image_order": "yx" if layout == (1, 0) else "xy",
                })

    def blocks(
        self,
        axis: str,
        size: int,
        overlap: int = 0,
        cancel: Optional["CancelToken"] = None,
    ) -> Sequence["NumericBlock"]:
        """按块读取原始体；沿扫描轴 ``T`` 永不切分。"""
        if self.block_source is None:
            raise ContractError(
                ErrorCode.INPUT_UNAVAILABLE,
                "该快照不支持分块读取（只有 source_raw 口径提供分块数据源）。",
            )
        return self.block_source.blocks(axis, size=size, overlap=overlap, cancel=cancel)

    @property
    def is_read_only(self) -> bool:
        return not self.array.flags.writeable

    @property
    def is_full_frame_sequence(self) -> bool:
        """是否为原始完整帧序列（区别于当前显示帧或时间区间求和）。"""
        return self.scope is DataScope.SOURCE_RAW and self.kind is DataKind.VOLUME_4D


@dataclass(frozen=True)
class Curve:
    """一维曲线结果。"""

    x: np.ndarray
    y: np.ndarray
    x_label: str = ""
    x_unit: str = ""
    y_label: str = ""
    y_unit: str = ""
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "x", as_readonly(self.x))
        object.__setattr__(self, "y", as_readonly(self.y))


@dataclass(frozen=True)
class Map2D:
    """二维数值结果，``array`` 形状为 ``(ny, nx)``。"""

    array: np.ndarray
    x: AxisSpec
    y: AxisSpec
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "array", as_readonly(self.array))


@dataclass(frozen=True)
class Volume3D:
    """三维体结果，``array`` 形状为 ``(nx, ny, nE)``。"""

    array: np.ndarray
    axes: Tuple[AxisSpec, AxisSpec, AxisSpec]
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "array", as_readonly(self.array))


@dataclass(frozen=True)
class Volume4D:
    """四维体结果，``array`` 形状为 ``(nx, ny, nE, nT)``。"""

    array: np.ndarray
    axes: Tuple[AxisSpec, AxisSpec, AxisSpec]
    scan: ScanAxisSpec
    name: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "array", as_readonly(self.array))


@dataclass(frozen=True)
class NumericVolumeResult:
    """交给 ``IDataService.register_derived_volume`` 另存为独立数据源的派生体。"""

    volume: Any
    title: str = ""
    provenance: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DatasetCandidate:
    """数据文件中的一个独立数据集候选（一个文件可包含多组独立数据集）。"""

    dataset_key: str
    display_name: str
    shape: Tuple[int, ...] = ()
    dims: Tuple[str, ...] = ()
    axes_preview: Tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "dataset_key": self.dataset_key,
            "display_name": self.display_name,
            "shape": list(self.shape),
            "dims": list(self.dims),
            "axes_preview": list(self.axes_preview),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ReaderProbeResult:
    """文件格式探测结果（支持多个读取器同时匹配时由用户显式选择）。"""

    reader_id: str
    display_name: str
    can_read: bool
    priority: int = 0
    datasets: Tuple[DatasetCandidate, ...] = ()
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reader_id": self.reader_id,
            "display_name": self.display_name,
            "can_read": bool(self.can_read),
            "priority": int(self.priority),
            "datasets": [item.to_dict() for item in self.datasets],
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PreparedDatasetResult:
    """外部数据读取器解析出的单组只读数据结果（由宿主统一走登记与轴分配）。"""

    array: np.ndarray
    axes: Tuple[AxisSpec, ...] = ()
    scan: Optional[ScanAxisSpec] = None
    dataset_key: str = ""
    display_name: str = ""
    reader_id: str = ""
    reader_version: str = ""
    reader_params: Mapping[str, Any] = field(default_factory=dict)
    file_digest: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "array", as_readonly(self.array))


@dataclass(frozen=True)
class SpectralAnalysisRequest:
    """ext.spectral_analyses 1.0 的只读输入。插件仍可按属性读取，不需构造请求。"""

    analysis_id: str
    page_id: str
    page_kind: str
    semantics: Mapping[str, Any]
    snapshot: DataSnapshot
    selection: Optional[Mapping[str, Any]] = None
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SourceProvenanceSpec:
    """数据源的稳定读取身份（配方复现按文件内容、读取器、数据集键与轴签名校验）。"""

    reader_id: str
    reader_version: str
    dataset_key: str = ""
    reader_params: Mapping[str, Any] = field(default_factory=dict)
    file_path: str = ""
    file_digest: str = ""
    shape: Tuple[int, ...] = ()
    axis_signatures: Tuple[Mapping[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reader_id": self.reader_id,
            "reader_version": self.reader_version,
            "dataset_key": self.dataset_key,
            "reader_params": dict(self.reader_params),
            "file_path": self.file_path,
            "file_digest": self.file_digest,
            "shape": list(self.shape),
            "axis_signatures": [dict(item) for item in self.axis_signatures],
        }


@dataclass(frozen=True)
class SourceReceipt:
    """数据源操作的结构化回执。"""

    ok: bool
    code: str
    message: str
    source_id: Optional[str] = None
    file_path: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "source_id": self.source_id,
            "file_path": self.file_path,
        }
