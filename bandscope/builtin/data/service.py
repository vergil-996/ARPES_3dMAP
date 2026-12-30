"""``IDataService`` implementation (``core.data``) for the bundled data plugin.

Owns loaded data sources in canonical role order, axis reassignment transactions,
per-source drawing ratios, view/page display-state bindings and read-only snapshot
capture in three explicit scopes:

* ``displayed_current`` -- what the view shows now: 4D single frame, time-interval
  sum, or a cropped/sliced 2D or 3D array with honest rotation/flip metadata.
* ``page_raw`` -- the same crop / interval / slice / mask semantics without display
  mapping (no E flip, Z rotation or rotation angle applied to metadata).
* ``source_raw`` -- the complete raw 3D/4D body, read-only, with a lazy block
  source (``DataSnapshot.blocks``) that never splits the scan axis ``T``.

The service never imports ``bandscope.app``; it reads workspace records only through
an injected provider returning an ``IWorkspaceService`` implementation.
"""
from __future__ import annotations

import copy
import logging
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.builtin.data import page_geometry
from bandscope.builtin.data.blocks import ArrayBlockSource
from bandscope.builtin.data.loader import cleanup_mat_directory
from bandscope.builtin.data.page_snapshots import capture_result
from bandscope.builtin.data.readers import (
    BUILTIN_MAT_READER_ID,
    BUILTIN_NPZ_READER_ID,
    DataReaderCatalog,
    build_axis_signatures,
    compute_file_digest,
    reader_params_identity,
)
from bandscope.builtin.data.model import (
    DataError,
    SourceCore,
    build_axis_spec,
    build_axis_specs,
    build_scan_spec,
    honest_axis_unit,
    is_monotonic_values,
    is_uniform_values,
)
from bandscope.builtin.data.volumes import (
    normalize_volume_result,
    write_derived_volume,
)
from bandscope.contracts.data import (
    AxisSpec,
    DataKind,
    DataScope,
    DataSnapshot,
    NumericVolumeResult,
    ScanAxisSpec,
    SourceProvenanceSpec,
    SourceReceipt,
    as_readonly,
)
from bandscope.contracts.errors import (
    BandScopeError,
    ContractError,
    ErrorCode,
    StalePluginInstanceError,
)
from bandscope.contracts.services import (
    EVENT_DATA_SOURCE_LOADED,
    EVENT_DATA_SOURCE_UNLOADED,
    PageRecord,
    SourceRecord,
)
from bandscope.core.axis_assignment import AxisAssignment
from bandscope.core.axis_interval import FourthAxisDragSettings
from bandscope.core.data_scope import is_page_input
from bandscope.core.drawing_ratio import DrawingRatio, resolve_default

_KNOWN_DISPLAY_KEYS = frozenset(
    {
        "frame_index",
        "time_range",
        "slice_axis",
        "slice_index",
        "slice_info",
        "crop_bounds",
        "mask",
        "e_flipped",
        "z_rotated",
        "rotation_deg",
        "denoise",
        "applied_ops",
    }
)
_AXIS_ROLES = ("X", "Y", "E")
_SLICE_AXIS_BY_NAME = {"X": 0, "Y": 1, "E": 2}


def _default_derived_root() -> Path:
    base = os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
    return Path(str(base)) / "BandScope" / "derived"


@dataclass
class PreparedSource:
    """已读盘并解析完成、尚未登记的数据源（可在工作线程生成，界面线程登记）。"""

    target: Path
    core: SourceCore
    temp_paths: List[Path] = field(default_factory=list)
    provenance: Optional[SourceProvenanceSpec] = None
    display_name: Optional[str] = None
    reader_handle: Any = None


@dataclass(frozen=True)
class PreparedBatch:
    """工作线程只准备，待界面线程核实请求仍有效后逐组登记。"""

    target: Path
    reader_id: str
    items: Iterable[Tuple[str, PreparedSource | SourceReceipt]]


@dataclass(frozen=True)
class ReaderChoiceRequired(SourceReceipt):
    readers: Tuple[Mapping[str, Any], ...] = ()

    def to_dict(self):
        return {**super().to_dict(), "readers": list(self.readers)}


@dataclass(frozen=True)
class DatasetImportReceipt(SourceReceipt):
    """保留旧命令的 source_id 入口，并向多组读取者交付逐组明细。"""

    reader_id: str = ""
    focused_source_id: Optional[str] = None
    results: Tuple[Mapping[str, Any], ...] = ()

    @property
    def source_ids(self):
        return tuple(r["source_id"] for r in self.results if r["ok"])

    @property
    def partial(self):
        return bool(self.source_ids) and not self.ok

    def to_dict(self):
        return {
            **super().to_dict(), "reader_id": self.reader_id, "partial": self.partial,
            "focused_source_id": self.focused_source_id, "source_ids": list(self.source_ids),
            "results": list(self.results),
        }


def prepare_source_file(path) -> Tuple[Optional[PreparedSource], Optional[SourceReceipt]]:
    """读取并解析 NPZ / MAT 文件（纯文件与数值推理，不触碰服务状态，可移出界面线程）。"""
    target = Path(str(path))
    try:
        catalog = DataReaderCatalog()
        reader_id, _ = catalog.list_datasets(target)
        core, provenance, display_name, temp_paths = catalog.read_dataset(target, reader_id=reader_id)
    except DataError as exc:
        return None, SourceReceipt(False, exc.code, exc.message)
    except Exception as exc:
        return None, SourceReceipt(False, "input_unavailable", f"加载数据文件失败：{exc}")
    return PreparedSource(target, core, temp_paths, provenance, display_name), None


def cleanup_prepared_source(prepared: Optional[PreparedSource | PreparedBatch], storage=None) -> None:
    if prepared is None:
        return
    if isinstance(prepared, PreparedBatch):
        for _, item in prepared.items:
            if isinstance(item, PreparedSource):
                cleanup_prepared_source(item, storage)
        return
    for temp in prepared.temp_paths:
        cleanup_mat_directory(temp, storage)
    prepared.temp_paths.clear()


@dataclass
class _SourceEntry:
    source_id: str
    display_name: str
    file_path: Optional[str]
    core: SourceCore
    generation: int
    temp_paths: List[Path] = field(default_factory=list)
    provenance: Optional[SourceProvenanceSpec] = None
    updating_axes: bool = False


@dataclass
class _Binding:
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    display_state: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class _CaptureRequest:
    view_id: Optional[str]
    page_id: Optional[str]
    source_id: Optional[str]
    display_state: Dict[str, Any]
    page: Any = None


class DataService:
    """Concrete ``IDataService`` provider with a small plugin-local extension API.

    Extension methods used by the bundled shell/workspace plugins and tests:
    ``load_source``, ``unload_source``, ``list_sources``, ``switch_source``,
    ``get_assignment``, ``auto_assignment``, ``reassign_axes``, ``reset_axes``,
    ``drawing_ratio``, ``set_drawing_ratio``, ``bind_view``, ``bind_page``,
    ``update_display_state``.
    """

    def __init__(
        self,
        *,
        compute: Any = None,
        logger: Optional[logging.Logger] = None,
        derived_root: Optional[Any] = None,
        storage: Any = None,
        workspace_provider: Optional[Callable[[], Any]] = None,
        event_publisher: Optional[Callable[[str, Mapping[str, Any]], None]] = None,
        transforms_provider: Optional[Callable[[], Sequence[Any]]] = None,
        page_types_provider: Optional[Callable[[], Sequence[Any]]] = None,
        data_proxy: Optional[Callable[[], Any]] = None,
        command_executor: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._compute = compute
        self._logger = logger or logging.getLogger("bandscope.builtin.data")
        self._storage = storage
        self._check_data = getattr(storage, "check_data", None) if not derived_root else None
        if not derived_root and storage is not None:
            derived_root = storage.path("derived")
        self._derived_root = Path(str(derived_root)) if derived_root else _default_derived_root()
        self._workspace_provider = workspace_provider
        self._event_publisher = event_publisher
        self._transforms_provider = transforms_provider
        self._page_types_provider = page_types_provider
        self._data_proxy = data_proxy
        self._command_executor = command_executor
        self._reader_catalog = DataReaderCatalog(storage=storage)
        self._lock = threading.RLock()
        self._sources: Dict[str, _SourceEntry] = {}
        self._order: List[str] = []
        self._active_source_id: Optional[str] = None
        self._generation_counter = 0
        self._valid_generations: set = set()
        self._view_bindings: Dict[str, _Binding] = {}
        self._page_bindings: Dict[str, _Binding] = {}
        self._active_view_id: Optional[str] = None
        self._active_page_id: Optional[str] = None
        self._drawing_ratios: Dict[str, DrawingRatio] = {}
        self._fourth_axis_drag: Dict[str, FourthAxisDragSettings] = {}
        self._closed = False

    # -- lifecycle --------------------------------------------------------

    def health_check(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            try:
                for entry in self._sources.values():
                    core = entry.core
                    if core.raw_data is None or core.axis_assignment is None:
                        return False
                    if core.raw_data.ndim != 4:
                        return False
            except Exception:
                return False
            return True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            generations = list(self._valid_generations)
            self._valid_generations.clear()
            temp_paths: List[Path] = []
            unloaded_ids: List[str] = []
            for entry in self._sources.values():
                temp_paths.extend(entry.temp_paths)
                unloaded_ids.append(entry.source_id)
            self._sources.clear()
            self._order.clear()
            self._active_source_id = None
            self._view_bindings.clear()
            self._page_bindings.clear()
            self._active_view_id = None
            self._active_page_id = None
            self._drawing_ratios.clear()
            self._fourth_axis_drag.clear()
            compute = self._compute
        for generation in generations:
            self._notify_invalidated(generation, compute)
        for path in temp_paths:
            cleanup_mat_directory(path, self._storage)
        for source_id in unloaded_ids:
            self._publish_event(EVENT_DATA_SOURCE_UNLOADED, {"source_id": source_id})

    def _publish_event(self, topic: str, payload: Mapping[str, Any]) -> None:
        publisher = self._event_publisher
        if publisher is None:
            return
        try:
            publisher(topic, dict(payload))
        except Exception as exc:  # noqa: BLE001 - 事件通知失败不影响数据操作结果
            try:
                self._logger.warning("数据事件发布失败 %s: %s", topic, exc)
            except Exception:
                pass

    def set_workspace_provider(self, provider: Optional[Callable[[], Any]]) -> None:
        with self._lock:
            self._workspace_provider = provider

    def set_compute_service(self, compute: Any) -> None:
        with self._lock:
            self._compute = compute

    def _notify_invalidated(self, generation: int, compute: Any = None) -> None:
        compute = self._compute if compute is None else compute
        if compute is None:
            return
        invalidate = getattr(compute, "invalidate_generation", None)
        if callable(invalidate):
            try:
                invalidate(int(generation))
            except Exception as exc:
                try:
                    self._logger.warning("通知计算服务作废数据代次失败：%s", exc)
                except Exception:
                    pass

    # -- internal helpers -------------------------------------------------

    def _next_generation_locked(self) -> int:
        self._generation_counter += 1
        self._valid_generations.add(self._generation_counter)
        return self._generation_counter

    @staticmethod
    def _next_source_id() -> str:
        return "src-" + uuid.uuid4().hex[:12]

    def is_generation_current(self, generation: int) -> bool:
        try:
            value = int(generation)
        except (TypeError, ValueError):
            return False
        with self._lock:
            return value in self._valid_generations

    def current_generation(self) -> int:
        with self._lock:
            return int(self._generation_counter)

    def _entry_or_raise(self, source_id: Optional[str]) -> _SourceEntry:
        with self._lock:
            if source_id is None:
                source_id = self._active_source_id
            if source_id is None:
                raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "尚未加载任何数据源，无法抓取数据。")
            entry = self._sources.get(str(source_id))
            if entry is None:
                raise ContractError(ErrorCode.SOURCE_NOT_FOUND, f"数据源不存在：{source_id}")
            return entry

    # -- sources ----------------------------------------------------------

    def list_sources(self) -> Tuple[Any, ...]:
        from bandscope.contracts.services import SourceRecord

        with self._lock:
            records = []
            for source_id in self._order:
                entry = self._sources.get(source_id)
                if entry is None:
                    continue
                core = entry.core
                if core.has_scan_axis:
                    shape = tuple(int(size) for size in core.raw_data.shape)
                    dims = ("X", "Y", "E", "T")
                else:
                    shape = tuple(int(size) for size in core.raw_data.shape[:3])
                    dims = ("X", "Y", "E")
                records.append(
                    SourceRecord(
                        source_id=entry.source_id,
                        display_name=entry.display_name,
                        file_path=entry.file_path,
                        shape=shape,
                        dims=dims,
                        is_active=(entry.source_id == self._active_source_id),
                        data_generation=int(entry.generation),
                    )
                )
            return tuple(records)

    def active_source_id(self) -> Optional[str]:
        with self._lock:
            return self._active_source_id

    def switch_source(self, source_id: str) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            entry = self._sources.get(str(source_id))
            if entry is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            self._active_source_id = entry.source_id
            return SourceReceipt(True, "ok", f"已切换到数据源：{entry.display_name}", source_id=entry.source_id)

    # -- source summary (G2-008 数据侧字段) ------------------------------

    def _active_backend_name(self) -> str:
        compute = self._compute
        if compute is None:
            return ""
        try:
            return str(compute.active_backend() or "")
        except Exception:
            return ""

    @staticmethod
    def _shape_and_dims(core: SourceCore) -> Tuple[Tuple[int, ...], Tuple[str, ...]]:
        if core.has_scan_axis:
            return tuple(int(size) for size in core.raw_data.shape), ("X", "Y", "E", "T")
        return tuple(int(size) for size in core.raw_data.shape[:3]), ("X", "Y", "E")

    def _summary_fields(self, entry: _SourceEntry) -> Dict[str, Any]:
        """摘要卡所需字段：轴分配摘要、待确认标记、告警与当前活动计算后端。"""
        core = entry.core
        assignment = getattr(core, "axis_assignment", None)
        summary = ""
        needs_confirmation = False
        warnings: Tuple[str, ...] = ()
        if assignment is not None:
            try:
                summary = str(assignment.summary() or "")
            except Exception:
                summary = ""
            try:
                needs_confirmation = bool(assignment.needs_confirmation)
            except Exception:
                needs_confirmation = False
            try:
                warnings = tuple(
                    str(item) for item in (getattr(assignment, "warnings", ()) or ()) if str(item)
                )
            except Exception:
                warnings = ()
        return {
            "backend": self._active_backend_name(),
            "assignment_summary": summary,
            "needs_confirmation": needs_confirmation,
            "warnings": warnings,
        }

    def source_summary(self, source_id: Optional[str] = None) -> Dict[str, Any]:
        """返回数据源摘要卡内容（1.x ``set_source_summary`` 的同源字段）。

        字段：``source_id`` / ``display_name`` / ``file_path`` / ``file_name`` /
        ``shape`` / ``dims`` / ``data_generation`` / ``backend`` /
        ``assignment_summary`` / ``needs_confirmation`` / ``warnings``。
        每次调用从当前核心状态即时计算，原地改轴后立即可见新摘要。
        """
        with self._lock:
            entry = self._entry_or_raise(source_id)
            core = entry.core
            shape, dims = self._shape_and_dims(core)
            if entry.file_path:
                file_name = os.path.basename(entry.file_path)
            else:
                file_name = entry.display_name
            payload: Dict[str, Any] = {
                "source_id": entry.source_id,
                "display_name": entry.display_name,
                "file_path": entry.file_path,
                "file_name": file_name,
                "shape": shape,
                "dims": dims,
                "data_generation": int(entry.generation),
            }
            payload.update(self._summary_fields(entry))
            return payload

    def _workspace_display_name(self, source_id: str) -> Optional[str]:
        workspace = self._workspace()
        if workspace is None:
            return None
        try:
            records = workspace.list_sources() or ()
        except Exception:
            return None
        for record in records:
            if str(getattr(record, "source_id", "")) == str(source_id):
                name = str(getattr(record, "display_name", "") or "").strip()
                return name or None
        return None

    def prepare_source(
        self, path, *, reader_id=None, dataset_keys=None, reader_params=None, cancel=None,
    ) -> Tuple[Optional[PreparedSource | PreparedBatch], Optional[SourceReceipt]]:
        """工作线程入口：只做读盘与解析，不修改服务状态；停用后立即返回。"""
        with self._lock:
            if self._closed:
                return None, SourceReceipt(False, "stale_instance", "数据服务已停用。")
        try:
            batch = self._read_groups(path, reader_id, dataset_keys, reader_params, cancel)
            items = tuple(batch.items)
        except BandScopeError as exc:
            if exc.code == ErrorCode.UNSUPPORTED_FORMAT:
                return None, SourceReceipt(False, "input_unavailable", f"不支持的数据文件类型：{Path(path).suffix}")
            if exc.code == ErrorCode.CONFIRMATION_REQUIRED and exc.details.get("readers"):
                return None, ReaderChoiceRequired(False, exc.code.value, exc.message, file_path=str(path),
                                                  readers=tuple(exc.details["readers"]))
            return None, SourceReceipt(False, exc.code.value, exc.message)
        except Exception as exc:
            return None, SourceReceipt(False, "input_unavailable", f"加载数据文件失败：{exc}")
        if len(items) == 1:
            item = items[0][1]
            return (None, item) if isinstance(item, SourceReceipt) else (item, None)
        return replace(batch, items=items), None

    def discard_prepared_source(self, prepared: Optional[PreparedSource | PreparedBatch]) -> None:
        cleanup_prepared_source(prepared, self._storage)

    def load_source(
        self,
        path,
        *,
        display_name: Optional[str] = None,
        activate: bool = True,
        auto_open: bool = False,
        reader_id: Optional[str] = None,
        dataset_keys: Optional[Sequence[str]] = None,
        reader_params: Optional[Mapping[str, Any]] = None,
    ) -> SourceReceipt:
        prepared, error = self.prepare_source(path, reader_id=reader_id, dataset_keys=dataset_keys,
                                              reader_params=reader_params)
        if error is not None:
            return error
        return self.commit_prepared_source(
            prepared,
            display_name=display_name,
            activate=activate,
            auto_open=auto_open,
        )

    def commit_prepared_source(
        self,
        prepared: Optional[PreparedSource | PreparedBatch],
        *,
        display_name: Optional[str] = None,
        activate: bool = True,
        auto_open: bool = False,
    ) -> SourceReceipt:
        """在界面线程登记已解析数据源，并同步发布 ``data.source_loaded``。"""
        if isinstance(prepared, PreparedBatch):
            return self._commit_groups(prepared, activate_first=activate, auto_open=auto_open)
        if not isinstance(prepared, PreparedSource):
            return SourceReceipt(False, "invalid_params", "尚未准备好待登记的数据源。")
        if prepared.reader_handle is not None and not prepared.reader_handle.is_valid():
            self.discard_prepared_source(prepared)
            return SourceReceipt(False, "stale_instance", "读取器实例已失效，请重新打开文件。")
        target = prepared.target
        core = prepared.core
        temp_paths = list(prepared.temp_paths)
        label = str(display_name).strip() if display_name is not None else (
            str(prepared.display_name).strip() if prepared.display_name else target.stem
        )
        if not label:
            label = target.stem or target.name
        provenance = prepared.provenance
        if provenance is None and target is not None:
            suffix = target.suffix.lower()
            rid = BUILTIN_NPZ_READER_ID if suffix == ".npz" else (BUILTIN_MAT_READER_ID if suffix == ".mat" else "builtin.data:unknown")
            digest = compute_file_digest(target) if target.is_file() else ""
            provenance = SourceProvenanceSpec(
                reader_id=rid,
                reader_version="1.0",
                dataset_key="default",
                reader_params={},
                file_path=str(target),
                file_digest=digest,
                shape=tuple(int(v) for v in (core.raw_data.shape if core.has_scan_axis else core.raw_data.shape[:3])),
                axis_signatures=build_axis_signatures(core),
            )
        with self._lock:
            if self._closed:
                self.discard_prepared_source(prepared)
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            source_id = self._next_source_id()
            generation = self._next_generation_locked()
            entry = _SourceEntry(
                source_id=source_id,
                display_name=label,
                file_path=str(target),
                core=core,
                generation=generation,
                temp_paths=temp_paths,
                provenance=provenance,
            )
            self._sources[source_id] = entry
            prepared.temp_paths.clear()  # The registered source now owns the lease.
            self._order.append(source_id)
            if activate:
                self._active_source_id = source_id
            is_active = self._active_source_id == source_id
            shape, dims = self._shape_and_dims(core)
            summary_fields = self._summary_fields(entry)
        record = SourceRecord(
            source_id=source_id,
            display_name=label,
            file_path=str(target),
            shape=shape,
            dims=dims,
            is_active=bool(is_active),
            data_generation=int(generation),
        )
        payload = {
            "source_id": record.source_id,
            "display_name": record.display_name,
            "file_path": record.file_path,
            "shape": tuple(record.shape),
            "dims": tuple(record.dims),
            "is_active": bool(record.is_active),
            "data_generation": int(record.data_generation),
            "has_scan_axis": bool(core.has_scan_axis),
            "auto_open": bool(auto_open),
            "updated": False,
        }
        payload.update(summary_fields)
        self._publish_event(EVENT_DATA_SOURCE_LOADED, payload)
        return SourceReceipt(
            True,
            "ok",
            f"已加载数据源：{label}",
            source_id=source_id,
            file_path=str(target),
        )

    # -- 外部读取器、多数据集批量导入与配方来源校验 -----------------------

    def register_readers_with_kernel(self, ctx: Any) -> None:
        self._reader_catalog.register_with_kernel(ctx)

    @property
    def reader_catalog(self) -> DataReaderCatalog:
        return self._reader_catalog

    def list_readers(self, *, available_only: bool = False) -> List[Dict[str, Any]]:
        return [item.to_dict() for item in self._reader_catalog.list_readers(available_only=available_only)]

    def file_dialog_filters(self) -> str:
        return self._reader_catalog.file_dialog_filters()

    def probe_file(self, path: str | Path) -> List[Dict[str, Any]]:
        return [item.to_dict() for item in self._reader_catalog.probe_file(path)]

    def list_datasets(self, path: str | Path, *, reader_id: Optional[str] = None) -> Dict[str, Any]:
        rid, candidates = self._reader_catalog.list_datasets(path, reader_id=reader_id)
        return {"reader_id": rid, "datasets": [item.to_dict() for item in candidates]}

    def source_provenance(self, source_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            sid = self._active_source_id if source_id is None else str(source_id)
            entry = self._sources.get(sid or "")
            if entry is None or entry.provenance is None:
                return None
            return copy.deepcopy(entry.provenance.to_dict())

    def load_datasets(
        self,
        path: str | Path,
        *,
        reader_id: Optional[str] = None,
        dataset_keys: Optional[Sequence[str]] = None,
        reader_params: Optional[Mapping[str, Any]] = None,
        activate_first: bool = True,
        auto_open: bool = False,
        cancel: Any = None,
    ) -> Dict[str, Any]:
        """从同一文件读取并登记一组或多组独立数据集；逐组报告成功/失败，优先聚焦首个成功源。"""
        try:
            batch = self._read_groups(path, reader_id, dataset_keys, reader_params, cancel)
        except BandScopeError as exc:
            return {"ok": False, "code": exc.code.value, "message": exc.message,
                    "reader_id": reader_id or "", "details": dict(exc.details), "results": []}
        except Exception as exc:
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value,
                    "message": str(exc), "reader_id": reader_id or "", "results": []}
        return self._commit_groups(batch, activate_first=activate_first, auto_open=auto_open).to_dict()

    def _read_groups(self, path, reader_id, dataset_keys, reader_params, cancel) -> PreparedBatch:
        """同步和后台打开共用分派。普通代理调用时逐组读取与登记，支持中途取消。"""
        target = Path(str(path))
        if not target.is_file():
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, f"找不到数据文件：{target}")
        if reader_params is not None and not isinstance(reader_params, Mapping):
            raise ContractError(ErrorCode.INVALID_PARAMS, "reader_params 必须是参数字典。")
        if dataset_keys is not None and (
            isinstance(dataset_keys, (str, bytes)) or not isinstance(dataset_keys, Sequence)
            or not dataset_keys or any(not isinstance(key, str) or not key.strip() for key in dataset_keys)
        ):
            raise ContractError(ErrorCode.INVALID_PARAMS, "请提供非空的数据集键列表。")
        rid, candidates = self._reader_catalog.list_datasets(target, reader_id=reader_id)
        available = [candidate.dataset_key for candidate in candidates] or ["default"]
        keys = list(dataset_keys) if dataset_keys is not None else available
        if any(not key for key in keys) or len(set(keys)) != len(keys):
            raise ContractError(ErrorCode.INVALID_PARAMS, "数据集键不能重复或为空。")
        handle = self._reader_catalog.bind_reader(rid)
        params = copy.deepcopy(dict(reader_params or {}))

        def items():
            for key in keys:
                if cancel is not None and getattr(cancel, "cancelled", False):
                    yield key, SourceReceipt(False, ErrorCode.CANCELLED.value, "已取消后续数据集导入，已完成的组已保留。")
                    break
                if key not in available:
                    yield key, SourceReceipt(False, ErrorCode.INPUT_UNAVAILABLE.value, f"未找到数据集 {key}。")
                    continue
                if handle is None and not reader_id and not params and rid == BUILTIN_NPZ_READER_ID:
                    prepared, error = prepare_source_file(target)
                    yield key, error if error is not None else prepared
                    continue
                try:
                    core, provenance, name, temps = self._reader_catalog.read_dataset(
                        target, reader_id=rid, dataset_key=key, reader_params=params, handle=handle,
                    )
                except Exception as exc:
                    code = exc.code.value if isinstance(exc, BandScopeError) else ErrorCode.INPUT_UNAVAILABLE.value
                    yield key, SourceReceipt(False, code, str(exc))
                    continue
                yield key, PreparedSource(target, core, temps, provenance, name, handle)

        return PreparedBatch(target, rid, items())

    def _commit_groups(self, batch: PreparedBatch, *, activate_first: bool, auto_open: bool) -> DatasetImportReceipt:
        results = []
        first_id = None
        for key, item in batch.items:
            if isinstance(item, SourceReceipt):
                receipt = item
                details = {}
            else:
                focus = bool(activate_first and first_id is None)
                try:
                    receipt = self.commit_prepared_source(item, activate=focus, auto_open=auto_open and focus)
                except Exception as exc:
                    self.discard_prepared_source(item)
                    receipt = SourceReceipt(False, ErrorCode.OUTPUT_VALIDATION_FAILED.value, str(exc))
                details = {"display_name": item.display_name,
                           "provenance": copy.deepcopy(item.provenance.to_dict()) if item.provenance else {}}
            if receipt.ok and first_id is None:
                first_id = receipt.source_id
            results.append({"dataset_key": key, **receipt.to_dict(), **details})
        failed = [r for r in results if not r["ok"]]
        count = len(results) - len(failed)
        message = f"已加载 {count} 组数据。"
        code = ErrorCode.OK.value
        if failed:
            code = "partial_success" if count else failed[0]["code"]
            message += "未加载的组：" + "；".join(f'{r["dataset_key"]}（{r["message"]}）' for r in failed)
        return DatasetImportReceipt(
            ok=not failed and bool(count), code=code, message=message,
            source_id=first_id, file_path=str(batch.target), reader_id=batch.reader_id, results=tuple(results),
            focused_source_id=first_id if activate_first and self.active_source_id() == first_id else None,
        )

    def reopen_source_from_provenance(
        self,
        provenance: Mapping[str, Any],
        *,
        activate: bool = False,
        auto_open: bool = False,
    ) -> SourceReceipt:
        """配方恢复专用：按文件内容、读取器、数据集键与轴签名校验复用或重新读取，禁止仅凭形状串用。"""
        if not isinstance(provenance, Mapping):
            return SourceReceipt(False, ErrorCode.INVALID_PARAMS.value, "缺少数据源来源描述。")
        reader_id = str(provenance.get("reader_id") or "").strip()
        reader_version = str(provenance.get("reader_version") or "").strip()
        dataset_key = str(provenance.get("dataset_key") or "default").strip()
        file_path = str(provenance.get("file_path") or "").strip()
        expected_digest = str(provenance.get("file_digest") or "").strip()
        try:
            expected_shape = tuple(int(v) for v in (provenance.get("shape") or ()))
            expected_axes = list(provenance.get("axis_signatures") or ())
            reader_params = copy.deepcopy(dict(provenance.get("reader_params") or {}))
            params_identity = reader_params_identity(reader_params)
        except (TypeError, ValueError, OverflowError) as exc:
            return SourceReceipt(False, ErrorCode.INVALID_PARAMS.value, f"数据源的读取条件无效：{exc}")

        # 旧配方缺少身份字段时仍可尝试从文件重新读取，不能把已经打开的源当作已核验。
        can_reuse = (reader_id and reader_version and provenance.get("dataset_key")
                     and expected_digest and expected_shape and expected_axes)
        with self._lock:
            for entry in self._sources.values() if can_reuse else ():
                p = entry.provenance
                if p is None:
                    continue
                if file_path and entry.file_path and Path(entry.file_path).resolve() != Path(file_path).resolve():
                    continue
                if p.reader_id != reader_id or p.reader_version != reader_version:
                    continue
                if p.dataset_key != dataset_key:
                    continue
                if p.file_digest != expected_digest or reader_params_identity(p.reader_params) != params_identity:
                    continue
                if expected_shape and tuple(p.shape) != expected_shape:
                    continue
                if expected_axes and list(p.axis_signatures) != expected_axes:
                    continue
                if activate:
                    self._active_source_id = entry.source_id
                return SourceReceipt(
                    True,
                    ErrorCode.OK.value,
                    f"复用已校验数据源：{entry.display_name}",
                    source_id=entry.source_id,
                    file_path=entry.file_path,
                )

        if not file_path or not Path(file_path).is_file():
            return SourceReceipt(
                False,
                ErrorCode.INPUT_UNAVAILABLE.value,
                f"找不到原数据文件：{file_path or '（未提供）'}，请重新定位。",
            )
        if expected_digest:
            actual_digest = compute_file_digest(file_path)
            if actual_digest != expected_digest:
                return SourceReceipt(
                    False,
                    ErrorCode.INPUT_UNAVAILABLE.value,
                    f"文件 {Path(file_path).name} 内容已变更，与配方记录摘要不一致，请重新定位。",
                )
        try:
            rid = reader_id or self._reader_catalog.list_datasets(file_path)[0]
            core, actual_prov, disp_name, temp_paths = self._reader_catalog.read_dataset(
                file_path,
                reader_id=rid,
                dataset_key=dataset_key,
                reader_params=reader_params,
                expected_version=reader_version,
            )
        except Exception as exc:
            code = exc.code.value if isinstance(exc, BandScopeError) else ErrorCode.INPUT_UNAVAILABLE.value
            return SourceReceipt(False, code, f"无法使用读取器 {reader_id or '默认'} 恢复数据集 {dataset_key}：{exc}")

        if (actual_prov.dataset_key != dataset_key
                or (expected_digest and actual_prov.file_digest != expected_digest)
                or (reader_version and reader_params_identity(actual_prov.reader_params) != params_identity)):
            for t in temp_paths:
                cleanup_mat_directory(t, self._storage)
            return SourceReceipt(
                False, ErrorCode.OUTPUT_VALIDATION_FAILED.value, f"数据集 {dataset_key} 的读取条件与配方不一致。",
            )
        if expected_shape and tuple(actual_prov.shape) != expected_shape:
            for t in temp_paths:
                cleanup_mat_directory(t, self._storage)
            return SourceReceipt(
                False,
                ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                f"数据集 {dataset_key} 形状 {actual_prov.shape} 与配方记录 {expected_shape} 不一致。",
            )
        if expected_axes and list(actual_prov.axis_signatures) != expected_axes:
            for t in temp_paths:
                cleanup_mat_directory(t, self._storage)
            return SourceReceipt(
                False,
                ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                f"数据集 {dataset_key} 轴信息与配方记录不一致，请重新定位。",
            )
        prepared = PreparedSource(
            target=Path(file_path),
            core=core,
            temp_paths=temp_paths,
            provenance=actual_prov,
            display_name=disp_name,
        )
        return self.commit_prepared_source(
            prepared,
            display_name=disp_name,
            activate=activate,
            auto_open=auto_open,
        )

    def unload_source(self, source_id: str) -> SourceReceipt:
        temp_paths: List[Path] = []
        generation = None
        with self._lock:
            if getattr(self._sources.get(str(source_id)), "updating_axes", False):
                return SourceReceipt(False, "revision_conflict", "目标数据源正在更新坐标。", source_id=source_id)
            entry = self._sources.pop(str(source_id), None)
            if entry is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            if entry.source_id in self._order:
                self._order.remove(entry.source_id)
            self._valid_generations.discard(entry.generation)
            generation = entry.generation
            temp_paths = list(entry.temp_paths)
            if self._active_source_id == entry.source_id:
                self._active_source_id = self._order[-1] if self._order else None
            for view_id in list(self._view_bindings):
                if self._view_bindings[view_id].source_id == entry.source_id:
                    del self._view_bindings[view_id]
            for page_id in list(self._page_bindings):
                if self._page_bindings[page_id].source_id == entry.source_id:
                    del self._page_bindings[page_id]
            self._drawing_ratios.pop(entry.source_id, None)
            self._fourth_axis_drag.pop(entry.source_id, None)
        if generation is not None:
            self._notify_invalidated(generation)
        for path in temp_paths:
            cleanup_mat_directory(path, self._storage)
        self._publish_event(EVENT_DATA_SOURCE_UNLOADED, {"source_id": entry.source_id})
        return SourceReceipt(True, "ok", f"已卸载数据源：{entry.display_name}", source_id=entry.source_id)

    # -- axes -------------------------------------------------------------

    def list_axes(self, source_id: Optional[str] = None) -> Tuple[AxisSpec, ...]:
        entry = self._entry_or_raise(source_id)
        core = entry.core
        axes: List[AxisSpec] = list(build_axis_specs(core))
        if core.has_scan_axis:
            values = core.coords["delay"]
            axes.append(
                AxisSpec(
                    role="T",
                    label=str(core.scan_name),
                    unit=honest_axis_unit(core, "T"),
                    values=as_readonly(np.asarray(values)),
                    is_monotonic=is_monotonic_values(values),
                    is_uniform=is_uniform_values(values),
                    is_flipped_display=False,
                )
            )
        return tuple(axes)

    def scan_axis(self, source_id: Optional[str] = None) -> Optional[ScanAxisSpec]:
        entry = self._entry_or_raise(source_id)
        return build_scan_spec(entry.core)

    def get_assignment(self, source_id: Optional[str] = None) -> AxisAssignment:
        entry = self._entry_or_raise(source_id)
        return entry.core.axis_assignment.clone()

    def auto_assignment(self, source_id: Optional[str] = None) -> AxisAssignment:
        entry = self._entry_or_raise(source_id)
        return entry.core.auto_axis_assignment.clone()

    def coordinate_candidates(self, source_id: Optional[str] = None) -> Dict[str, np.ndarray]:
        entry = self._entry_or_raise(source_id)
        return dict(entry.core.coordinate_candidates)

    def coordinate_candidate_units(
        self, source_id: Optional[str] = None
    ) -> Dict[str, Dict[str, Optional[str]]]:
        entry = self._entry_or_raise(source_id)
        return {
            str(role): dict(values)
            for role, values in entry.core.coordinate_candidate_units.items()
        }

    def original_coordinate_candidates(self, source_id: Optional[str] = None) -> Dict[str, np.ndarray]:
        entry = self._entry_or_raise(source_id)
        return dict(entry.core.original_coordinate_candidates)

    def original_coordinate_candidate_units(
        self, source_id: Optional[str] = None
    ) -> Dict[str, Dict[str, Optional[str]]]:
        entry = self._entry_or_raise(source_id)
        return {
            str(role): dict(values)
            for role, values in entry.core.original_coordinate_candidate_units.items()
        }

    # -- in-place calibration / page geometry transaction -----------------

    @staticmethod
    def _core_coords_map(core: SourceCore) -> Dict[str, np.ndarray]:
        return {
            "X": np.asarray(core.coords["X"], dtype=np.float64).reshape(-1),
            "Y": np.asarray(core.coords["Y"], dtype=np.float64).reshape(-1),
            "E": np.asarray(core.coords["E"], dtype=np.float64).reshape(-1),
            "delay": np.asarray(core.coords.get("delay", np.array([0.0])), dtype=np.float64).reshape(-1),
        }

    @staticmethod
    def _page_params(page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
            if isinstance(params, Mapping):
                return dict(params)
        return {}

    def _plan_page_geometry_updates(
        self,
        source_id: str,
        old_core: SourceCore,
        new_core: SourceCore,
        *,
        allow_clear: bool,
    ) -> Tuple[List[Tuple[str, Dict[str, Any], Dict[str, Any], Optional[int]]], int, int, List[str]]:
        """计算该源所有页面的参数换算（纯计算，不修改工作区）。"""
        workspace = self._workspace()
        if workspace is None:
            return [], 0, 0, []
        pages = list(workspace.list_pages(source_id) or ())
        old_coords = self._core_coords_map(old_core)
        new_coords = self._core_coords_map(new_core)
        mapping_changed = page_geometry.axis_mapping_changed(old_core, new_core)
        scan_changed = bool(
            mapping_changed
            and (
                old_core.has_scan_axis != new_core.has_scan_axis
                or int(old_core.raw_data.shape[3]) != int(new_core.raw_data.shape[3])
            )
        )
        planned = []
        page_ids: List[str] = []
        remapped_pages = 0
        cleared_pages = 0
        for page in pages:
            page_id = str(getattr(page, "page_id", "") or "")
            if not page_id:
                continue
            page_ids.append(page_id)
            params = self._page_params(page)
            if not params:
                continue
            page_kind = str(getattr(page, "page_kind", "") or "")
            cleared = False
            if mapping_changed:
                updates = page_geometry.clear_geometry_params(params, clear_scan=scan_changed)
                cleared = bool(updates)
            else:
                try:
                    updates = page_geometry.remap_geometry_params(
                        params, page_kind, old_coords, new_coords
                    )
                except Exception:
                    if not allow_clear:
                        raise
                    updates = page_geometry.clear_geometry_params(params)
                    cleared = bool(updates)
            if not updates:
                continue
            old_values = {key: copy.deepcopy(params.get(key)) for key in updates}
            revision = page.provenance.get("params_revision", 0) if isinstance(page, PageRecord) else None
            planned.append((page_id, old_values, updates, revision))
            if cleared:
                cleared_pages += 1
            else:
                remapped_pages += 1
        return planned, remapped_pages, cleared_pages, page_ids

    def _commit_page_geometry_updates(
        self,
        workspace: Any,
        planned: Sequence[Tuple[str, Dict[str, Any], Dict[str, Any], Optional[int]]],
        applied: List[Tuple[str, Dict[str, Any]]],
    ) -> List[Tuple[str, Dict[str, Any]]]:
        for page_id, old_values, updates, revision in planned:
            # 未声明参数修订的旧版工作区保持原有调用签名。
            guard = {} if revision is None else {"expected_params_revision": revision}
            receipt = workspace.update_page_params(str(page_id), updates, recompute=False, **guard)
            if not bool(getattr(receipt, "ok", False)):
                if getattr(receipt, "code", "") == ErrorCode.REVISION_CONFLICT.value:
                    raise ContractError(ErrorCode.REVISION_CONFLICT, receipt.message)
                raise RuntimeError(
                    str(getattr(receipt, "message", "") or f"更新页面参数失败：{page_id}")
                )
            applied.append((str(page_id), old_values))
        return applied

    def _rollback_page_geometry_updates(
        self,
        workspace: Any,
        applied: Sequence[Tuple[str, Dict[str, Any]]],
    ) -> None:
        for page_id, old_values in reversed(list(applied)):
            try:
                workspace.update_page_params(str(page_id), old_values, recompute=False)
            except Exception as exc:  # noqa: BLE001 - 回滚失败记录日志，不掩盖原始错误
                try:
                    self._logger.warning("回滚页面参数失败 %s: %s", page_id, exc)
                except Exception:
                    pass

    @staticmethod
    def _source_page_ids(workspace: Any, source_id: str) -> List[str]:
        if workspace is None:
            return []
        try:
            pages = list(workspace.list_pages(source_id) or ())
        except Exception:
            return []
        return [
            str(getattr(page, "page_id", "") or "")
            for page in pages
            if str(getattr(page, "page_id", "") or "")
        ]

    @staticmethod
    def _coords_payload(coords: Mapping[str, np.ndarray]) -> Dict[str, List[float]]:
        return {
            str(role): np.asarray(values, dtype=np.float64).reshape(-1).tolist()
            for role, values in coords.items()
        }

    def _selection_command(self, command_id: str, **kwargs: Any) -> Any:
        executor = self._command_executor
        if executor is None:
            return None
        receipt = executor(str(command_id), **kwargs)
        if receipt is None:
            return None
        if not bool(getattr(receipt, "ok", False)):
            code = str(getattr(receipt, "code", "") or "")
            if code in ("unknown_command", "command_unavailable"):
                return None
            raise RuntimeError(
                str(getattr(receipt, "message", "") or f"命令执行失败：{command_id}")
            )
        return getattr(receipt, "result", None)

    def _remap_live_selections(
        self,
        page_ids: Sequence[str],
        old_core: SourceCore,
        new_core: SourceCore,
        *,
        clear: bool,
        on_error_clear: bool,
    ) -> Any:
        ids = [str(page_id) for page_id in page_ids if page_id]
        if not ids or self._command_executor is None:
            return None
        result = self._selection_command(
            "builtin.crop_selection:remap_selections",
            page_ids=ids,
            old_coords=self._coords_payload(self._core_coords_map(old_core)),
            new_coords=self._coords_payload(self._core_coords_map(new_core)),
            clear=bool(clear),
            on_error_clear=bool(on_error_clear),
        )
        if isinstance(result, Mapping) and not bool(result.get("ok", False)):
            raise RuntimeError(str(result.get("message") or "更新框选几何失败"))
        if isinstance(result, Mapping):
            return result.get("snapshot")
        return None

    def _restore_live_selections(self, snapshot: Any) -> None:
        if snapshot is None or self._command_executor is None:
            return
        try:
            result = self._selection_command(
                "builtin.crop_selection:restore_selections",
                snapshot=snapshot,
            )
            if isinstance(result, Mapping) and not bool(result.get("ok", True)):
                raise RuntimeError(str(result.get("message") or "恢复框选几何失败"))
        except Exception as exc:  # noqa: BLE001 - 回滚失败记录日志，不掩盖原始错误
            try:
                self._logger.warning("回滚框选几何失败：%s", exc)
            except Exception:
                pass

    def apply_calibration(
        self,
        source_id: Optional[str] = None,
        *,
        kind: str = "momentum",
        x: Any = None,
        y: Any = None,
        e: Any = None,
        units: Optional[Mapping[str, Optional[str]]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        expected_data_generation: Optional[int] = None,
    ) -> SourceReceipt:
        """原位定标事务：保留源 id/原始强度/页面树，重映射受影响页面的几何参数。

        失败（坐标非法、版本过期、页面参数换算或写入失败）整体回滚到定标前状态。
        """
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            try:
                entry = self._entry_or_raise(source_id)
            except ContractError as exc:
                return SourceReceipt(False, exc.code.value, str(exc))
            sid = entry.source_id
            old_core = entry.core
            old_generation = int(entry.generation)
            try:
                expected = self._require_int(expected_data_generation, "expected_data_generation", allow_none=True)
            except ContractError as exc:
                return SourceReceipt(False, exc.code.value, exc.message, source_id=sid)
            if entry.updating_axes or (expected is not None and expected != old_generation):
                return SourceReceipt(
                    False, ErrorCode.REVISION_CONFLICT.value, "数据源已变化，请重新打开定标。", source_id=sid
                )
        try:
            # 未显式改单位的轴保留原单位；复制输入，避免提交后提供者修改候选数组。
            merged_units = {role: honest_axis_unit(old_core, role) for role in _AXIS_ROLES}
            merged_units.update(units or {})
            coords = {
                role: np.array(value, dtype=np.float64, copy=True)
                for role, value in (("x", x), ("y", y), ("e", e)) if value is not None
            }
            new_core = old_core.copy_with_calibrated_coordinates(**coords, units=merged_units)
        except Exception as exc:
            return SourceReceipt(False, "invalid_params", f"无法应用定标：{exc}", source_id=sid)
        workspace = self._workspace()
        try:
            planned, remapped_pages, cleared_pages, page_ids = self._plan_page_geometry_updates(
                sid, old_core, new_core, allow_clear=False
            )
        except Exception as exc:
            return SourceReceipt(
                False, "invalid_params", f"无法换算页面范围：{exc}", source_id=sid
            )
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            current = self._sources.get(sid)
            if current is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{sid}")
            if current.updating_axes or current.core is not old_core or int(current.generation) != old_generation:
                return SourceReceipt(
                    False, ErrorCode.REVISION_CONFLICT.value, "数据源已变化，请重新打开定标。", source_id=sid
                )
            new_generation = self._next_generation_locked()
            current.updating_axes = True
            current.core = new_core
            current.generation = new_generation
        applied: List[Tuple[str, Dict[str, Any]]] = []
        selection_snapshot: Any = None
        try:
            if workspace is not None and planned:
                self._commit_page_geometry_updates(workspace, planned, applied)
            if workspace is not None and page_ids:
                selection_snapshot = self._remap_live_selections(
                    page_ids,
                    old_core,
                    new_core,
                    clear=page_geometry.axis_mapping_changed(old_core, new_core),
                    on_error_clear=False,
                )
        except Exception as exc:
            if workspace is not None:
                self._rollback_page_geometry_updates(workspace, applied)
            self._restore_live_selections(selection_snapshot)
            with self._lock:
                current = self._sources.get(sid)
                if current is not None and current.core is new_core:
                    current.core = old_core
                    current.generation = old_generation
                self._valid_generations.discard(new_generation)
            code = exc.code.value if isinstance(exc, BandScopeError) else ErrorCode.INVALID_PARAMS.value
            return SourceReceipt(False, code, f"无法更新页面参数：{exc}", source_id=sid)
        finally:
            with self._lock:
                entry.updating_axes = False
        with self._lock:
            self._valid_generations.discard(old_generation)
            if current is not None and current.core is new_core:
                updated_payload = {
                    "source_id": current.source_id,
                    "display_name": current.display_name,
                    "file_path": current.file_path,
                    "shape": self._shape_and_dims(new_core)[0],
                    "dims": self._shape_and_dims(new_core)[1],
                    "is_active": self._active_source_id == current.source_id,
                    "data_generation": int(new_generation),
                    "has_scan_axis": bool(new_core.has_scan_axis),
                    "auto_open": False,
                    "updated": True,
                }
                updated_payload.update(self._summary_fields(current))
            else:
                updated_payload = None
        self._notify_invalidated(old_generation)
        if updated_payload is not None:
            workspace_name = self._workspace_display_name(sid)
            if workspace_name:
                updated_payload["display_name"] = workspace_name
            self._publish_event(EVENT_DATA_SOURCE_LOADED, updated_payload)
        label = {
            "momentum": "动量",
            "momentum_zero": "动量零点",
            "energy": "能量",
            "energy_zero": "能量零点",
            "axis_spacing": "坐标间距",
            "axis_zero": "坐标零点",
            "slice_spacing": "间距",
            "slice_zero": "零点",
        }.get(str(kind), "坐标")
        message = f"已原位应用{label}定标"
        if remapped_pages:
            message += f"；已换算 {remapped_pages} 个页面的坐标范围"
        if cleared_pages:
            message += f"；已清理 {cleared_pages} 个无法换算的页面参数"
        message += "。"
        return SourceReceipt(True, "ok", message, source_id=sid)

    @staticmethod
    def _coerce_assignment(core: SourceCore, value: Any) -> AxisAssignment:
        if isinstance(value, AxisAssignment):
            return value.clone()
        if isinstance(value, Mapping):
            data = dict(value)
            data.setdefault("array_key", core.array_key)
            data.setdefault("original_shape", list(core.axis_assignment.original_shape))
            if "role_order" not in data or "axis_roles" not in data:
                raise ValueError("轴分配映射缺少 role_order 或 axis_roles。")
            if "scan_type" not in data and "scan_kind" in data:
                data["scan_type"] = data["scan_kind"]
            if isinstance(data.get("axis_roles"), Mapping):
                data["axis_roles"] = dict(data["axis_roles"])
            if isinstance(data.get("coord_keys"), Mapping):
                data["coord_keys"] = dict(data["coord_keys"])
            if isinstance(data.get("coord_units"), Mapping):
                data["coord_units"] = dict(data["coord_units"])
            return AxisAssignment.from_layout(data)
        raise ValueError("轴分配必须是 AxisAssignment 或布局映射。")

    def reassign_axes(
        self,
        source_id: str,
        assignment: Any,
        *,
        as_new_source: bool = False,
        restore_original_coordinates: bool = False,
    ) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            entry = self._sources.get(str(source_id))
            if entry is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            if entry.updating_axes:
                return SourceReceipt(False, "revision_conflict", "目标数据源正在更新坐标。", source_id=source_id)
            old_core = entry.core
        try:
            coerced = self._coerce_assignment(old_core, assignment)
            updated = coerced.clone()
            updated.manual = True
            new_core = old_core.copy_with_assignment(
                updated, restore_original_coordinates=restore_original_coordinates
            )
        except Exception as exc:
            # Transaction boundary: the existing source stays untouched on any failure.
            return SourceReceipt(False, "invalid_params", f"轴分配无效：{exc}")
        if as_new_source:
            with self._lock:
                if self._closed:
                    return SourceReceipt(False, "stale_instance", "数据服务已停用。")
                current = self._sources.get(str(source_id))
                if current is None:
                    return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
                new_id = self._next_source_id()
                generation = self._next_generation_locked()
                label = current.display_name + "（重分配）"
                created = _SourceEntry(
                    source_id=new_id,
                    display_name=label,
                    file_path=None,
                    core=new_core,
                    generation=generation,
                )
                self._sources[new_id] = created
                self._order.append(new_id)
                shape, dims = self._shape_and_dims(new_core)
                payload = {
                    "source_id": new_id,
                    "display_name": label,
                    "file_path": None,
                    "shape": shape,
                    "dims": dims,
                    "is_active": True,
                    "data_generation": int(generation),
                    "has_scan_axis": bool(new_core.has_scan_axis),
                    "auto_open": True,
                    "updated": False,
                }
                payload.update(self._summary_fields(created))
            # 作为新数据源打开：发布 loaded 事件 → 工作区登记/激活并自动建立主页。
            self._publish_event(EVENT_DATA_SOURCE_LOADED, payload)
            return SourceReceipt(
                True, "ok", f"已按新轴分配建立数据源：{label}", source_id=new_id
            )
        workspace = self._workspace()
        try:
            planned, remapped_pages, cleared_pages, page_ids = self._plan_page_geometry_updates(
                str(source_id), old_core, new_core, allow_clear=True
            )
        except Exception:
            planned, remapped_pages, cleared_pages = [], 0, 0
            page_ids = self._source_page_ids(workspace, str(source_id))
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            current = self._sources.get(str(source_id))
            if current is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            if current.updating_axes or current.core is not old_core:
                return SourceReceipt(False, "revision_conflict", "目标数据源已变化。", source_id=source_id)
            old_generation = current.generation
            new_generation = self._next_generation_locked()
            current.updating_axes = True
            current.core = new_core
            current.generation = new_generation
        applied: List[Tuple[str, Dict[str, Any]]] = []
        selection_snapshot: Any = None
        try:
            if workspace is not None and planned:
                self._commit_page_geometry_updates(workspace, planned, applied)
            if workspace is not None and page_ids:
                selection_snapshot = self._remap_live_selections(
                    page_ids,
                    old_core,
                    new_core,
                    clear=page_geometry.axis_mapping_changed(old_core, new_core),
                    on_error_clear=True,
                )
        except Exception as exc:
            if workspace is not None:
                self._rollback_page_geometry_updates(workspace, applied)
            self._restore_live_selections(selection_snapshot)
            with self._lock:
                current = self._sources.get(str(source_id))
                if current is not None and current.core is new_core:
                    current.core = old_core
                    current.generation = old_generation
                self._valid_generations.discard(new_generation)
            return SourceReceipt(False, "invalid_params", f"无法更新页面参数：{exc}", source_id=source_id)
        finally:
            with self._lock:
                entry.updating_axes = False
        with self._lock:
            self._valid_generations.discard(old_generation)
            updated_payload = {
                "source_id": current.source_id,
                "display_name": current.display_name,
                "file_path": current.file_path,
                "shape": self._shape_and_dims(new_core)[0],
                "dims": self._shape_and_dims(new_core)[1],
                "is_active": self._active_source_id == current.source_id,
                "data_generation": int(new_generation),
                "has_scan_axis": bool(new_core.has_scan_axis),
                "auto_open": False,
                "updated": True,
            }
            updated_payload.update(self._summary_fields(current))
        self._notify_invalidated(old_generation)
        workspace_name = self._workspace_display_name(current.source_id)
        if workspace_name:
            updated_payload["display_name"] = workspace_name
        # 原地改轴后重发 data.source_loaded（updated=True），供工作区刷新源记录与摘要卡。
        self._publish_event(EVENT_DATA_SOURCE_LOADED, updated_payload)
        if cleared_pages:
            message = (
                f"轴分配已更新；已换算 {remapped_pages} 个页面参数，"
                f"无法换算的 {cleared_pages} 个页面参数已清除，请重新设置区间与选区。"
            )
        elif remapped_pages:
            message = f"轴分配已更新；已换算 {remapped_pages} 个页面的坐标范围。"
        else:
            message = "轴分配已更新。"
        return SourceReceipt(True, "ok", message, source_id=current.source_id)

    def reset_axes(self, source_id: str, *, as_new_source: bool = False) -> SourceReceipt:
        entry = self._entry_or_raise(source_id)
        return self.reassign_axes(
            source_id,
            entry.core.auto_axis_assignment,
            as_new_source=as_new_source,
            restore_original_coordinates=True,
        )

    # -- fourth axis drag settings (G2-011：归属到数据源) ------------------

    def fourth_axis_drag(self, source_id: Optional[str] = None) -> FourthAxisDragSettings:
        entry = self._entry_or_raise(source_id)
        with self._lock:
            return self._fourth_axis_drag.get(entry.source_id, FourthAxisDragSettings())

    def set_fourth_axis_drag(self, source_id: str, settings: Any) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            entry = self._sources.get(str(source_id))
            if entry is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
        try:
            if isinstance(settings, FourthAxisDragSettings):
                value = settings
            elif isinstance(settings, Mapping):
                value = FourthAxisDragSettings(
                    str(settings.get("docking") or "auto"),
                    str(settings.get("continuous_pan") or "physical"),
                )
            elif isinstance(settings, (list, tuple)) and len(settings) == 2:
                value = FourthAxisDragSettings(str(settings[0]), str(settings[1]))
            else:
                raise ValueError("扫描轴滑块设置必须是 FourthAxisDragSettings 或映射。")
        except (TypeError, ValueError) as exc:
            return SourceReceipt(False, "invalid_params", f"扫描轴滑块设置无效：{exc}", source_id=source_id)
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            if entry.source_id not in self._sources:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            self._fourth_axis_drag[entry.source_id] = value
        return SourceReceipt(
            True, "ok", "扫描轴滑块停靠设置已更新。", source_id=entry.source_id
        )

    def restore_fourth_axis_drag(self, mapping: Any) -> None:
        """从持久化设置恢复按源保存的扫描轴滑块设置（插件重载后回显）。"""
        if not isinstance(mapping, Mapping):
            return
        restored: Dict[str, FourthAxisDragSettings] = {}
        for source_id, raw in mapping.items():
            sid = str(source_id or "").strip()
            if not sid:
                continue
            try:
                if isinstance(raw, Mapping):
                    restored[sid] = FourthAxisDragSettings(
                        str(raw.get("docking") or "auto"),
                        str(raw.get("continuous_pan") or "physical"),
                    )
            except (TypeError, ValueError):
                continue
        with self._lock:
            self._fourth_axis_drag.update(restored)

    def fourth_axis_drag_snapshot(self) -> Dict[str, Dict[str, str]]:
        with self._lock:
            return {
                str(source_id): {
                    "docking": settings.docking,
                    "continuous_pan": settings.continuous_pan,
                }
                for source_id, settings in self._fourth_axis_drag.items()
            }

    # -- drawing ratio ----------------------------------------------------

    def drawing_ratio(self, source_id: Optional[str] = None) -> DrawingRatio:
        entry = self._entry_or_raise(source_id)
        with self._lock:
            return self._drawing_ratios.get(entry.source_id, DrawingRatio())

    def default_drawing_ratio(self, source_id: Optional[str] = None):
        entry = self._entry_or_raise(source_id)
        core = entry.core
        coords = {role: core.coords[role] for role in _AXIS_ROLES}
        sources = {role: core.coord_sources.get(role) for role in _AXIS_ROLES}
        units = {role: core.coord_units.get(role) for role in _AXIS_ROLES}
        return resolve_default(coords, sources, units)

    def set_drawing_ratio(self, source_id: str, ratio: Any) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            entry = self._sources.get(str(source_id))
            if entry is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
        try:
            if isinstance(ratio, DrawingRatio):
                value = ratio
            elif isinstance(ratio, Mapping):
                value = DrawingRatio.from_mapping(ratio)
            elif isinstance(ratio, (list, tuple)) and len(ratio) == 3:
                value = DrawingRatio(x=ratio[0], y=ratio[1], e=ratio[2])
            else:
                raise ValueError("绘制比例必须是 DrawingRatio、三元素序列或映射。")
        except (ValueError, TypeError) as exc:
            return SourceReceipt(False, "invalid_params", f"绘制比例无效：{exc}")
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            if entry.source_id not in self._sources:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            self._drawing_ratios[entry.source_id] = value
        return SourceReceipt(True, "ok", "绘制比例已更新。", source_id=entry.source_id)

    def set_drawing_ratio_axis(self, source_id: str, axis: str, value: Any) -> SourceReceipt:
        with self._lock:
            entry = self._sources.get(str(source_id))
            if entry is None:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            current = self._drawing_ratios.get(entry.source_id, DrawingRatio())
        try:
            updated = current.with_axis(axis, value)
        except (ValueError, TypeError) as exc:
            return SourceReceipt(False, "invalid_params", f"绘制比例无效：{exc}")
        return self.set_drawing_ratio(source_id, updated)

    def reset_drawing_ratio(self, source_id: str) -> SourceReceipt:
        return self.set_drawing_ratio(source_id, DrawingRatio())

    # -- view / page bindings ---------------------------------------------

    def _binding_receipt(self, source_id: Optional[str], message: str) -> SourceReceipt:
        return SourceReceipt(True, "ok", message, source_id=source_id)

    def bind_view(
        self,
        view_id: str,
        *,
        source_id: Optional[str] = None,
        page_id: Optional[str] = None,
        display_state: Optional[Mapping[str, Any]] = None,
    ) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            resolved_source = source_id
            if resolved_source is None and page_id is not None:
                page_binding = self._page_bindings.get(str(page_id))
                if page_binding is not None:
                    resolved_source = page_binding.source_id
            if resolved_source is not None and str(resolved_source) not in self._sources:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{resolved_source}")
            state = dict(display_state or {})
            self._view_bindings[str(view_id)] = _Binding(
                source_id=str(resolved_source) if resolved_source is not None else None,
                page_id=str(page_id) if page_id is not None else None,
                display_state=state,
            )
            if self._active_view_id is None:
                self._active_view_id = str(view_id)
            return self._binding_receipt(resolved_source, f"视图 {view_id} 已绑定。")

    def bind_page(
        self,
        page_id: str,
        *,
        source_id: Optional[str] = None,
        display_state: Optional[Mapping[str, Any]] = None,
    ) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            if source_id is not None and str(source_id) not in self._sources:
                return SourceReceipt(False, "source_not_found", f"数据源不存在：{source_id}")
            self._page_bindings[str(page_id)] = _Binding(
                source_id=str(source_id) if source_id is not None else None,
                page_id=str(page_id),
                display_state=dict(display_state or {}),
            )
            if self._active_page_id is None:
                self._active_page_id = str(page_id)
            return self._binding_receipt(source_id, f"页面 {page_id} 已绑定。")

    def update_display_state(self, view_id: str, changes: Mapping[str, Any]) -> SourceReceipt:
        if not isinstance(changes, Mapping):
            return SourceReceipt(False, "invalid_params", "display_state 更新必须是映射。")
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            binding = self._view_bindings.get(str(view_id))
            if binding is None:
                return SourceReceipt(False, "view_not_found", f"视图未绑定数据：{view_id}")
            merged = dict(binding.display_state)
            merged.update(dict(changes))
            binding.display_state = merged
            return self._binding_receipt(binding.source_id, f"视图 {view_id} 显示状态已更新。")

    def unbind_view(self, view_id: str) -> None:
        with self._lock:
            self._view_bindings.pop(str(view_id), None)
            if self._active_view_id == str(view_id):
                self._active_view_id = next(iter(self._view_bindings), None)

    def unbind_page(self, page_id: str) -> None:
        with self._lock:
            self._page_bindings.pop(str(page_id), None)
            if self._active_page_id == str(page_id):
                self._active_page_id = next(iter(self._page_bindings), None)

    def set_active_page(self, page_id: Optional[str]) -> None:
        with self._lock:
            self._active_page_id = str(page_id) if page_id is not None else None

    def set_active_view(self, view_id: Optional[str]) -> None:
        with self._lock:
            self._active_view_id = str(view_id) if view_id is not None else None

    # -- workspace event wiring -------------------------------------------

    def _on_workspace_view_opened(self, payload: Mapping[str, Any]) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "").strip()
        if not view_id:
            return
        view_state = str(payload.get("view_state") or "bound")
        page_id = payload.get("page_id")
        if view_state == "empty" or not page_id:
            self.unbind_view(view_id)
            return
        source_id = payload.get("source_id")
        self.bind_view(
            view_id,
            source_id=str(source_id) if source_id is not None else None,
            page_id=str(page_id),
        )

    def _on_workspace_view_closed(self, payload: Mapping[str, Any]) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "").strip()
        if view_id:
            self.unbind_view(view_id)

    def _on_workspace_page_created(self, payload: Mapping[str, Any]) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        page_id = str(payload.get("page_id") or "").strip()
        if not page_id:
            return
        source_id = payload.get("source_id")
        self.bind_page(
            page_id,
            source_id=str(source_id) if source_id is not None else None,
        )

    def _on_workspace_page_deleted(self, payload: Mapping[str, Any]) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        page_id = str(payload.get("page_id") or "").strip()
        if not page_id:
            return
        with self._lock:
            stale_views = [
                view_id
                for view_id, binding in self._view_bindings.items()
                if binding.page_id == page_id
            ]
        for view_id in stale_views:
            self.unbind_view(view_id)
        self.unbind_page(page_id)

    def _on_workspace_source_changed(self, payload: Mapping[str, Any]) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        source_id = payload.get("source_id")
        with self._lock:
            if source_id is None:
                self._active_source_id = None
                return
            sid = str(source_id).strip()
            if sid and sid in self._sources:
                self._active_source_id = sid

    # -- workspace lookup -------------------------------------------------

    def _workspace(self) -> Any:
        provider = self._workspace_provider
        if provider is None:
            return None
        try:
            return provider()
        except Exception:
            return None

    @staticmethod
    def _workspace_view(workspace: Any, view_id: Optional[str]):
        if workspace is None:
            return None
        try:
            if view_id is not None:
                views = workspace.list_views() or ()
                for record in views:
                    if str(getattr(record, "view_id", "")) == str(view_id):
                        return record
                return None
            return workspace.active_view()
        except Exception:
            return None

    @staticmethod
    def _workspace_page(workspace: Any, page_id: Optional[str]):
        if workspace is None:
            return None
        try:
            if page_id is not None:
                return workspace.get_page(str(page_id))
            return workspace.active_page()
        except Exception:
            return None

    @staticmethod
    def _workspace_display_state(page: Any) -> Dict[str, Any]:
        if page is None:
            return {}
        provenance = getattr(page, "provenance", None)
        if not isinstance(provenance, Mapping):
            return {}
        nested = provenance.get("display_state")
        if isinstance(nested, Mapping):
            return dict(nested)
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return {key: value for key, value in params.items() if key in _KNOWN_DISPLAY_KEYS}
        return {key: value for key, value in provenance.items() if key in _KNOWN_DISPLAY_KEYS}

    def _resolve_target(self, view_id: Optional[str], page_id: Optional[str]) -> _CaptureRequest:
        with self._lock:
            explicit_view = view_id is not None
            explicit_page = page_id is not None
            workspace = self._workspace()
            resolved_view = str(view_id) if explicit_view else None
            resolved_page = str(page_id) if explicit_page else None
            ws_view = None
            if explicit_view:
                ws_view = self._workspace_view(workspace, resolved_view)
            elif not explicit_page:
                ws_view = self._workspace_view(workspace, None)
                if ws_view is not None:
                    candidate = getattr(ws_view, "view_id", None)
                    if candidate is not None:
                        resolved_view = str(candidate)
                elif self._active_view_id is not None:
                    resolved_view = self._active_view_id
                    ws_view = self._workspace_view(workspace, resolved_view)
            binding_view = self._view_bindings.get(resolved_view) if resolved_view else None
            associated = getattr(ws_view if ws_view is not None else binding_view, "page_id", None)
            if explicit_page and explicit_view and associated != resolved_page:
                raise ContractError(ErrorCode.VIEW_NOT_FOUND, "指定视图与指定页面不匹配。")
            if resolved_page is None and associated:
                resolved_page = str(associated)
            ws_page = self._workspace_page(workspace, resolved_page)
            if ws_page is None and resolved_page is None and not explicit_view:
                ws_page = self._workspace_page(workspace, None)
                if ws_page is not None:
                    candidate = getattr(ws_page, "page_id", None)
                    if candidate:
                        resolved_page = str(candidate)
            if (
                resolved_page is None
                and not explicit_view
                and self._active_page_id is not None
                and self._active_page_id in self._page_bindings
            ):
                resolved_page = self._active_page_id
            binding_page = self._page_bindings.get(resolved_page) if resolved_page else None
            if explicit_view and binding_view is None and ws_view is None:
                raise ContractError(ErrorCode.VIEW_NOT_FOUND, f"视图不存在或未绑定：{view_id}")
            if explicit_view and ws_view is not None and not associated:
                raise ContractError(ErrorCode.VIEW_NOT_FOUND, f"视图未绑定页面：{view_id}")
            if explicit_page and binding_page is None and ws_page is None:
                raise ContractError(ErrorCode.PAGE_NOT_FOUND, f"页面不存在：{page_id}")
            view_matches_page = binding_view is not None and binding_view.page_id in (None, resolved_page)
            ws_view_matches_page = ws_view is not None and (
                getattr(ws_view, "page_id", None) in (None, resolved_page)
            )
            if explicit_page:
                candidates = [
                    binding_page.source_id if binding_page is not None else None,
                    getattr(ws_page, "source_id", None) if ws_page is not None else None,
                    binding_view.source_id if view_matches_page else None,
                    getattr(ws_view, "source_id", None) if ws_view_matches_page else None,
                ]
            else:
                candidates = [
                    binding_view.source_id if view_matches_page else None,
                    getattr(ws_view, "source_id", None) if ws_view_matches_page else None,
                    binding_page.source_id if binding_page is not None else None,
                    getattr(ws_page, "source_id", None) if ws_page is not None else None,
                ]
            source_id: Optional[str] = None
            for candidate in candidates:
                if candidate:
                    source_id = str(candidate)
                    break
            if ws_page is not None:
                # 包括 source_id=None：无源结果不能借用活动源或旧视图绑定。
                source_id = getattr(ws_page, "source_id", None)
            elif source_id is None and not resolved_page and not explicit_view:
                source_id = self._active_source_id
            state: Dict[str, Any] = {}
            state.update(self._workspace_display_state(ws_page))
            if binding_page is not None and binding_page.source_id in (None, source_id):
                state.update(binding_page.display_state)
            if (
                view_matches_page
                and binding_view is not None
                and binding_view.source_id in (None, source_id)
            ):
                state.update(binding_view.display_state)
            return _CaptureRequest(
                view_id=resolved_view,
                page_id=resolved_page,
                source_id=source_id,
                display_state=state,
                page=ws_page,
            )

    # -- snapshot capture -------------------------------------------------

    def capture_view_data(
        self,
        view_id: Optional[str] = None,
        page_id: Optional[str] = None,
        *,
        scope: str = "displayed_current",
        include_source_transforms: bool = True,
    ) -> DataSnapshot:
        with self._lock:
            if self._closed:
                raise StalePluginInstanceError("数据服务已停用，无法抓取数据。")
            if isinstance(scope, DataScope):
                scope_value = scope.value
            else:
                scope_value = str(scope)
            valid = {item.value for item in DataScope}
            if scope_value not in valid:
                raise ContractError(
                    ErrorCode.INVALID_PARAMS,
                    f"未知的数据抓取口径：{scope}（应为 displayed_current / page_raw / source_raw）。",
                )
            request = self._resolve_target(view_id, page_id)
            if not request.source_id and (scope_value == DataScope.SOURCE_RAW.value or request.page is None):
                raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "目标没有可读取的数据源。")
            entry = self._entry_or_raise(request.source_id) if request.source_id else None
            if scope_value == DataScope.SOURCE_RAW.value:
                snapshot = self._build_source_raw(entry, request)
                if not include_source_transforms:
                    return snapshot
                snapshot, applied = self._transform_snapshot(snapshot)
                return self._record_applied_transforms(snapshot, applied)
            page = request.page
            provider = self._page_provider(page)
            source_page = getattr(provider, "uses_source_snapshot", False)
            apply_regions = scope_value == "page_raw" and callable(getattr(provider, "apply_page_regions", None))
            if provider is None or (source_page and not apply_regions) or is_page_input(request.page_id):
                if entry is None:
                    raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "目标没有可读取的数据源。")
                return self._build_scoped_snapshot(
                    entry, request, scope_value, include_source_transforms=include_source_transforms,
                )
            generation = entry.generation if entry is not None else 0
            revision = page.provenance.get("params_revision", 0)

        def read_input(input_scope, transforms):
            with self._lock:
                if entry is None:
                    raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "无源页没有底层帧或切面。")
                if self._sources.get(entry.source_id) is not entry or generation != entry.generation:
                    raise ContractError(ErrorCode.REVISION_CONFLICT, "页面数据源已变化。")
                return self._build_scoped_snapshot(
                    entry, request, "page_raw" if scope_value == "page_raw" else DataScope(input_scope).value,
                    include_source_transforms=transforms,
                )

        # 已登记的结果页由页型解释。调用外部页型时释放锁，结束后复查来源与页修订。
        result = capture_result(
            provider, page, self._data_proxy(), scope=DataScope(scope_value), view_id=request.view_id,
            generation=generation, include_source_transforms=include_source_transforms, read_input=read_input,
        )
        with self._lock:
            current = self._workspace_page(self._workspace(), request.page_id)
            if (self._closed or current is None or current.provenance.get("params_revision", 0) != revision
                    or current.source_id != page.source_id or self._page_provider(current) is not provider
                    or (entry is not None and (
                        self._sources.get(entry.source_id) is not entry or generation != entry.generation
                    ))):
                raise ContractError(ErrorCode.REVISION_CONFLICT, "读取期间目标页面、页型或来源已经变化。")
        return result

    def _page_provider(self, page):
        if page is None or self._page_types_provider is None:
            return None
        providers = tuple(self._page_types_provider() or ())
        if not providers and isinstance(page.provenance.get("display_state"), Mapping):
            return None
        for provider in providers:
            if (getattr(provider, "page_kind", None) == page.page_kind
                    and not getattr(provider, "is_missing_plugin_placeholder", False)):
                return provider
        raise ContractError(ErrorCode.PLUGIN_PROVIDER_MISSING, f"找不到页型提供者：{page.page_kind}")

    def _record_applied_transforms(
        self, snapshot: DataSnapshot, applied: Sequence[str]
    ) -> DataSnapshot:
        ids = [str(item) for item in applied or () if str(item)]
        if not ids:
            return snapshot
        metadata = dict(snapshot.metadata or {})
        metadata["applied_transforms"] = list(ids)
        metadata["applied_transform_ids"] = list(ids)
        metadata["source_transforms"] = list(ids)
        metadata["source_transform_ids"] = list(ids)
        metadata["applied_source_transforms"] = list(ids)
        return replace(snapshot, metadata=metadata)

    def _transform_snapshot(
        self, snapshot: DataSnapshot
    ) -> Tuple[DataSnapshot, List[str]]:
        provider = self._transforms_provider
        if provider is None:
            return snapshot, []
        try:
            contributions = tuple(provider() or ())
        except Exception:
            return snapshot, []
        current = snapshot
        applied: List[str] = []
        for item in contributions:
            try:
                matches = getattr(item, "matches", None)
                transform = getattr(item, "transform", None)
                if not callable(matches) or not callable(transform):
                    continue
                if not bool(matches(current.source_id, int(current.data_generation))):
                    continue
                result = transform(current)
                if result is current:
                    continue
                if (not isinstance(result, DataSnapshot) or result.source_id != current.source_id
                        or result.data_generation != current.data_generation or result.kind != current.kind
                        or result.array.shape != current.array.shape
                        or (result.mask is not None and result.mask.shape != result.array.shape)):
                    raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "源级变换改变了来源、维数或掩膜形状。")
                if current.block_source is not None and result.block_source is current.block_source:
                    result = self._rebind_block_source(result)
                current = result
                transform_id = str(getattr(item, "transform_id", "") or "")
                if transform_id:
                    applied.append(transform_id)
            except BandScopeError:
                raise
            except Exception as exc:
                raise ContractError(ErrorCode.INPUT_UNAVAILABLE, f"源级变换执行失败：{exc}") from exc
        return current, applied

    @staticmethod
    def _rebind_block_source(snapshot: DataSnapshot) -> DataSnapshot:
        """变换改写数组后重建分块读取源，避免 blocks() 静默返回原始体。"""
        if snapshot.block_source is None:
            return snapshot
        array = np.asarray(snapshot.array)
        if array.ndim < 3:
            return replace(snapshot, block_source=None)
        coords: Dict[str, np.ndarray] = {}
        for axis in tuple(getattr(snapshot, "axes", ()) or ()):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in ("X", "Y", "E"):
                continue
            try:
                coords[role] = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            except Exception:
                return replace(snapshot, block_source=None)
        for index, role in enumerate(("X", "Y", "E")):
            values = coords.get(role)
            if values is None or int(values.size) != int(array.shape[index]):
                return replace(snapshot, block_source=None)
        try:
            rebuilt = ArrayBlockSource(array, coords_by_role=coords)
        except Exception:
            return replace(snapshot, block_source=None)
        return replace(snapshot, block_source=rebuilt)

    def _build_source_raw(self, entry: _SourceEntry, request: _CaptureRequest) -> DataSnapshot:
        core = entry.core
        has_scan = core.has_scan_axis
        if has_scan:
            array = as_readonly(core.raw_data)
            kind = DataKind.VOLUME_4D
            roles = ("X", "Y", "E", "T")
        else:
            array = as_readonly(core.raw_data[..., 0])
            kind = DataKind.VOLUME_3D
            roles = ("X", "Y", "E")
        block_source = ArrayBlockSource(
            array,
            coords_by_role={
                "X": core.coords["X"],
                "Y": core.coords["Y"],
                "E": core.coords["E"],
            },
        )
        metadata = {
            "scope": DataScope.SOURCE_RAW.value,
            "array_axis_order": tuple(range(array.ndim)),
            "source_shape": tuple(int(size) for size in array.shape),
            "coord_sources": {role: core.coord_sources.get(role) for role in _AXIS_ROLES},
            "axes_roles": list(roles),
            "has_scan_axis": bool(has_scan),
            "frame_count": int(core.frame_count),
            "scan_type": str(core.scan_kind) if has_scan else None,
            "scan_name": str(core.scan_name) if has_scan else None,
            "file_path": entry.file_path,
            "block_axes": ["X", "Y", "E"],
            "scan_axis_never_chunked": True,
        }
        return DataSnapshot(
            scope=DataScope.SOURCE_RAW,
            kind=kind,
            source_id=entry.source_id,
            array=array,
            axes=build_axis_specs(core),
            data_generation=int(entry.generation),
            page_id=request.page_id,
            view_id=request.view_id,
            scan=build_scan_spec(core),
            metadata=metadata,
            block_source=block_source,
        )

    @staticmethod
    def _require_int(value: Any, name: str, *, allow_none: bool = False) -> Optional[int]:
        if value is None:
            if allow_none:
                return None
            raise ContractError(ErrorCode.INVALID_PARAMS, f"缺少整数参数 {name}。")
        if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
            raise ContractError(ErrorCode.INVALID_PARAMS, f"{name} 必须是整数。")
        return int(value)

    def _parse_display_state(
        self,
        core: SourceCore,
        state: Mapping[str, Any],
        scope_value: str,
    ) -> Dict[str, Any]:
        if not isinstance(state, Mapping):
            raise ContractError(ErrorCode.INVALID_PARAMS, "display_state 必须是映射。")
        has_scan = core.has_scan_axis
        nx, ny, ne, nt = (int(size) for size in core.raw_data.shape)
        dims_by_role = {"X": nx, "Y": ny, "E": ne}
        state = dict(state)

        frame_index_raw = state.get("frame_index")
        time_range_raw = state.get("time_range")
        aggregation = "single_volume"
        frame_index: Optional[int] = None
        time_range: Optional[Tuple[int, int]] = None
        time_interval: Optional[Tuple[float, float]] = None
        default_frame = False
        if frame_index_raw is not None and time_range_raw is not None:
            raise ContractError(
                ErrorCode.INVALID_PARAMS,
                "display_state 不能同时设置 frame_index 与 time_range。",
            )
        if time_range_raw is not None:
            if not has_scan:
                raise ContractError(
                    ErrorCode.INVALID_PARAMS,
                    "静态三维数据源没有扫描轴，不支持时间区间求和。",
                )
            if isinstance(time_range_raw, (str, bytes)) or not isinstance(time_range_raw, (list, tuple)):
                raise ContractError(ErrorCode.INVALID_PARAMS, "time_range 必须是两个帧索引的序列。")
            if len(time_range_raw) != 2:
                raise ContractError(ErrorCode.INVALID_PARAMS, "time_range 必须包含两个帧索引。")
            low = self._require_int(time_range_raw[0], "time_range[0]")
            high = self._require_int(time_range_raw[1], "time_range[1]")
            low, high = min(low, high), max(low, high)
            if low < 0 or high >= nt:
                raise ContractError(
                    ErrorCode.INVALID_PARAMS,
                    f"time_range [{low}, {high}] 超出扫描帧范围 [0, {nt - 1}]。",
                )
            aggregation = "time_interval_sum"
            time_range = (low, high)
            scan_values = core.coords["delay"]
            first = float(scan_values[low])
            second = float(scan_values[high])
            time_interval = (min(first, second), max(first, second))
        elif frame_index_raw is not None:
            index = self._require_int(frame_index_raw, "frame_index")
            if not has_scan and index != 0:
                raise ContractError(ErrorCode.INVALID_PARAMS, "静态三维数据源的 frame_index 只能为 0。")
            if index < 0 or index >= nt:
                raise ContractError(
                    ErrorCode.INVALID_PARAMS,
                    f"frame_index {index} 超出扫描帧范围 [0, {nt - 1}]。",
                )
            aggregation = "single_frame"
            frame_index = index if has_scan else None
        elif has_scan:
            aggregation = "single_frame"
            frame_index = 0
            default_frame = True
        else:
            aggregation = "single_volume"
            frame_index = None

        slice_role: Optional[str] = None
        slice_index: Optional[int] = None
        slice_axis_raw = state.get("slice_axis")
        slice_index_raw = state.get("slice_index")
        slice_info_raw = state.get("slice_info")
        if slice_axis_raw is None and slice_info_raw is not None:
            if not isinstance(slice_info_raw, Mapping):
                raise ContractError(ErrorCode.INVALID_PARAMS, "slice_info 必须是映射。")
            slice_axis_raw = slice_info_raw.get("axis")
            slice_index_raw = slice_info_raw.get("index")
        if slice_axis_raw is not None:
            if isinstance(slice_axis_raw, str):
                name = slice_axis_raw.strip().upper()
                if name not in _SLICE_AXIS_BY_NAME:
                    raise ContractError(ErrorCode.INVALID_PARAMS, f"slice_axis 必须是 X/Y/E：{slice_axis_raw}")
                slice_role = name
            elif (
                isinstance(slice_axis_raw, (int, np.integer))
                and not isinstance(slice_axis_raw, bool)
                and int(slice_axis_raw) in (0, 1, 2)
            ):
                slice_role = _AXIS_ROLES[int(slice_axis_raw)]
            else:
                raise ContractError(ErrorCode.INVALID_PARAMS, f"slice_axis 必须是 X/Y/E：{slice_axis_raw}")
            if slice_index_raw is None:
                raise ContractError(ErrorCode.INVALID_PARAMS, "设置 slice_axis 时必须同时提供 slice_index。")
            slice_index = self._require_int(slice_index_raw, "slice_index")
            if slice_index < 0 or slice_index >= dims_by_role[slice_role]:
                raise ContractError(
                    ErrorCode.INVALID_PARAMS,
                    f"slice_index {slice_index} 超出轴 {slice_role} 的范围 [0, {dims_by_role[slice_role] - 1}]。",
                )
        elif slice_index_raw is not None:
            raise ContractError(ErrorCode.INVALID_PARAMS, "未设置 slice_axis 时不能提供 slice_index。")

        crop_map: Dict[str, Tuple[int, int]] = {
            "X": (0, nx - 1),
            "Y": (0, ny - 1),
            "E": (0, ne - 1),
        }
        crop_flat: Optional[List[int]] = None
        crop_raw = state.get("crop_bounds")
        if crop_raw is not None:
            if isinstance(crop_raw, (str, bytes)) or not isinstance(crop_raw, (list, tuple)) or len(crop_raw) != 6:
                raise ContractError(ErrorCode.INVALID_PARAMS, "crop_bounds 必须是六个整数 [X0,X1,Y0,Y1,E0,E1]。")
            parsed = []
            for position, item in enumerate(crop_raw):
                value = self._require_int(item, f"crop_bounds[{position}]")
                if value < 0:
                    raise ContractError(ErrorCode.INVALID_PARAMS, "crop_bounds 不能包含负索引。")
                parsed.append(value)
            crop_flat = []
            for axis_pos, role in enumerate(_AXIS_ROLES):
                low, high = parsed[2 * axis_pos], parsed[2 * axis_pos + 1]
                if low > high:
                    low, high = high, low
                dim = dims_by_role[role]
                if low < 0 or high >= dim:
                    raise ContractError(
                        ErrorCode.INVALID_PARAMS,
                        f"crop_bounds 在轴 {role} 的范围 [{low}, {high}] 超出 [0, {dim - 1}]。",
                    )
                crop_map[role] = (int(low), int(high))
                crop_flat.extend((int(low), int(high)))
        if slice_role is not None and slice_index is not None:
            low, high = crop_map[slice_role]
            if slice_index < low or slice_index > high:
                raise ContractError(ErrorCode.INVALID_PARAMS, "切片索引不在裁剪范围内。")

        mapping_active = scope_value == DataScope.DISPLAYED_CURRENT.value
        if mapping_active:
            e_flipped = bool(state.get("e_flipped", False))
            z_rotated = bool(state.get("z_rotated", False))
            rotation_raw = state.get("rotation_deg", 0.0)
            if rotation_raw is None:
                rotation_raw = 0.0
            if isinstance(rotation_raw, bool) or not isinstance(rotation_raw, (int, float, np.integer, np.floating)):
                raise ContractError(ErrorCode.INVALID_PARAMS, "rotation_deg 必须是有限数字。")
            rotation_deg = float(rotation_raw)
            if not np.isfinite(rotation_deg):
                raise ContractError(ErrorCode.INVALID_PARAMS, "rotation_deg 必须是有限数字。")
        else:
            e_flipped = False
            z_rotated = False
            rotation_deg = 0.0

        return {
            "aggregation": aggregation,
            "frame_index": frame_index,
            "time_range": time_range,
            "time_interval": time_interval,
            "default_frame": default_frame,
            "slice_role": slice_role,
            "slice_index": slice_index,
            "crop_map": crop_map,
            "crop_flat": crop_flat,
            "e_flipped": e_flipped,
            "z_rotated": z_rotated,
            "rotation_deg": rotation_deg,
            "mask": state.get("mask"),
            "denoise": state.get("denoise"),
            "applied_ops": state.get("applied_ops"),
        }

    def _build_scoped_snapshot(
        self,
        entry: _SourceEntry,
        request: _CaptureRequest,
        scope_value: str,
        *,
        include_source_transforms: bool = True,
    ) -> DataSnapshot:
        core = entry.core
        has_scan = core.has_scan_axis
        parsed = self._parse_display_state(core, request.display_state, scope_value)

        base_source = self._build_source_raw(entry, request)
        if include_source_transforms:
            transformed_source, applied_transforms = self._transform_snapshot(base_source)
        else:
            transformed_source, applied_transforms = base_source, []
        working = np.asarray(transformed_source.array)
        valid = transformed_source.mask
        if not has_scan:
            working = working[..., None]
            if valid is not None:
                valid = valid[..., None]

        if parsed["aggregation"] == "time_interval_sum":
            low, high = parsed["time_range"]
            volume = np.sum(working[..., low: high + 1], axis=3, dtype=np.float32)
            if valid is not None:
                valid = np.all(valid[..., low: high + 1], axis=3)
        elif parsed["aggregation"] == "single_frame":
            index = parsed["frame_index"]
            if index is None:
                index = 0
            volume = working[..., int(index)]
            if valid is not None:
                valid = valid[..., int(index)]
        else:
            volume = working[..., 0]
            if valid is not None:
                valid = valid[..., 0]
        volume = as_readonly(np.asarray(volume))

        slice_role = parsed["slice_role"]
        slice_index = parsed["slice_index"]
        if slice_role is not None:
            axis_index = _SLICE_AXIS_BY_NAME[slice_role]
            sliced = np.take(volume, int(slice_index), axis=axis_index)
            if valid is not None:
                valid = np.take(valid, int(slice_index), axis=axis_index)
            roles_out = tuple(role for role in _AXIS_ROLES if role != slice_role)
        else:
            sliced = volume
            roles_out = _AXIS_ROLES
        crop_map = parsed["crop_map"]
        crop_slices = tuple(slice(crop_map[role][0], crop_map[role][1] + 1) for role in roles_out)
        data = as_readonly(np.asarray(sliced[crop_slices]))

        mapping_active = scope_value == DataScope.DISPLAYED_CURRENT.value
        e_flipped = parsed["e_flipped"] if mapping_active else False
        axes = tuple(
            build_axis_spec(
                core,
                role,
                ranges={role: crop_map[role] for role in roles_out},
                is_flipped_display=(e_flipped and role == "E"),
            )
            for role in roles_out
        )
        kind = DataKind.VOLUME_3D if len(roles_out) == 3 else DataKind.MAP_2D
        mask = parsed["mask"]
        if mask is not None:
            mask_array = np.asarray(mask)
            if tuple(mask_array.shape) != tuple(data.shape):
                raise ContractError(
                    ErrorCode.INVALID_PARAMS,
                    f"掩膜形状 {tuple(mask_array.shape)} 与抓取结果形状 {tuple(data.shape)} 不一致。",
                )
            mask = mask_array
        if valid is not None:
            source_mask = np.asarray(valid[crop_slices], dtype=bool)
            mask = source_mask if mask is None else np.logical_and(mask, source_mask)
        metadata: Dict[str, Any] = {
            "scope": scope_value,
            "array_axis_order": tuple(range(data.ndim)),
            "aggregation": parsed["aggregation"],
            "frame_index": parsed["frame_index"],
            "time_range": list(parsed["time_range"]) if parsed["time_range"] is not None else None,
            "time_interval": list(parsed["time_interval"]) if parsed["time_interval"] is not None else None,
            "default_frame": bool(parsed["default_frame"]),
            "slice": (
                {"axis": slice_role, "index": int(slice_index)}
                if slice_role is not None
                else None
            ),
            "crop_bounds": list(parsed["crop_flat"]) if parsed["crop_flat"] is not None else None,
            "result_shape": tuple(int(size) for size in data.shape),
            "axes_roles": list(roles_out),
            "source_shape": tuple(int(size) for size in core.raw_data.shape),
            "coord_sources": {role: core.coord_sources.get(role) for role in _AXIS_ROLES},
            "has_scan_axis": bool(has_scan),
            "e_flipped": bool(parsed["e_flipped"]) if mapping_active else False,
            "z_rotated": bool(parsed["z_rotated"]) if mapping_active else False,
            "rotation_deg": float(parsed["rotation_deg"]) if mapping_active else 0.0,
        }
        if parsed["denoise"] is not None:
            metadata["denoise"] = parsed["denoise"]
        if parsed["applied_ops"] is not None:
            metadata["applied_ops"] = parsed["applied_ops"]
        applied_ids = [str(item) for item in applied_transforms if str(item)]
        if applied_ids:
            metadata["applied_transforms"] = list(applied_ids)
            metadata["applied_transform_ids"] = list(applied_ids)
            metadata["source_transforms"] = list(applied_ids)
            metadata["source_transform_ids"] = list(applied_ids)
            metadata["applied_source_transforms"] = list(applied_ids)
        if not mapping_active:
            metadata["display_mapping_stripped"] = True
        return DataSnapshot(
            scope=DataScope(scope_value),
            kind=kind,
            source_id=entry.source_id,
            array=data,
            axes=axes,
            data_generation=int(entry.generation),
            page_id=request.page_id,
            view_id=request.view_id,
            scan=build_scan_spec(core),
            frame_index=parsed["frame_index"],
            time_interval=parsed["time_interval"],
            rotation_deg=float(parsed["rotation_deg"]) if mapping_active else 0.0,
            e_flipped=bool(parsed["e_flipped"]) if mapping_active else False,
            z_rotated=bool(parsed["z_rotated"]) if mapping_active else False,
            mask=mask,
            metadata=metadata,
        )

    # -- derived volumes --------------------------------------------------

    def register_derived_volume(
        self,
        result: NumericVolumeResult,
        *,
        activate: bool = False,
        auto_open: bool = False,
    ) -> SourceReceipt:
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            derived_root = self._derived_root
        try:
            normalized = normalize_volume_result(result)
            if self._check_data:
                self._check_data()
            target = write_derived_volume(normalized, derived_root)
        except DataError as exc:
            return SourceReceipt(False, exc.code, exc.message)
        except Exception as exc:
            return SourceReceipt(False, "output_validation_failed", f"派生体另存失败：{exc}")
        try:
            core, provenance, _, _ = self._reader_catalog.read_dataset(
                target, reader_id=BUILTIN_NPZ_READER_ID
            )
        except Exception as exc:
            try:
                target.unlink()
            except OSError:
                pass
            return SourceReceipt(False, "output_validation_failed", f"派生体回读打开失败：{exc}")
        with self._lock:
            if self._closed:
                return SourceReceipt(False, "stale_instance", "数据服务已停用。")
            source_id = self._next_source_id()
            generation = self._next_generation_locked()
            label = normalized.title or normalized.name or target.stem
            entry = _SourceEntry(
                source_id=source_id,
                display_name=label,
                file_path=str(target),
                core=core,
                generation=generation,
                provenance=provenance,
            )
            self._sources[source_id] = entry
            self._order.append(source_id)
            if activate:
                self._active_source_id = source_id
            is_active = self._active_source_id == source_id
            shape, dims = self._shape_and_dims(core)
            summary_fields = self._summary_fields(entry)
            record = SourceRecord(
                source_id=source_id,
                display_name=label,
                file_path=str(target),
                shape=shape,
                dims=dims,
                is_active=bool(is_active),
                data_generation=int(generation),
            )
        payload = {
            "source_id": record.source_id,
            "display_name": record.display_name,
            "file_path": record.file_path,
            "shape": tuple(record.shape),
            "dims": tuple(record.dims),
            "is_active": bool(record.is_active),
            "data_generation": int(record.data_generation),
            "has_scan_axis": bool(core.has_scan_axis),
            "auto_open": bool(auto_open),
            "updated": False,
        }
        payload.update(summary_fields)
        self._publish_event(EVENT_DATA_SOURCE_LOADED, payload)
        return SourceReceipt(
            True,
            "ok",
            f"派生体已另存并打开为独立数据源：{label}",
            source_id=source_id,
            file_path=str(target),
        )
