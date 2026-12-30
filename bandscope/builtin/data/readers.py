# -*- coding: utf-8 -*-
"""``builtin.data`` 的统一数据读取器目录（``ext.data_readers``）。

内置 NPZ / MAT 读取器与第三方插件贡献的读取器共用同一发现、探测、多数据集枚举与准备路径。
零 Qt 导入；文件选择对话框、加载命令与配方恢复共用本目录。
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.builtin.data.loader import cleanup_mat_directory, load_mat_core, load_npz_core
from bandscope.builtin.data.model import DataError, SourceCore, honest_axis_unit
from bandscope.contracts.data import (
    AxisSpec,
    DatasetCandidate,
    PreparedDatasetResult,
    ReaderProbeResult,
    ScanAxisSpec,
    SourceProvenanceSpec,
)
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.services import EXT_DATA_READERS
from bandscope.core.axis_assignment import AxisAssignment, SCAN_UNKNOWN

READER_POINT_VERSION = "1.0"
BUILTIN_NPZ_READER_ID = "builtin.data:npz"
BUILTIN_MAT_READER_ID = "builtin.data:mat"


def reader_params_identity(params: Mapping[str, Any]) -> str:
    """按配方中的 JSON 表示比较；字典次序无关，保留布尔、数值与字符串的区别。"""
    return json.dumps(dict(params), sort_keys=True, ensure_ascii=False, allow_nan=False)


def compute_file_digest(path: str | Path) -> str:
    """计算数据文件内容的 SHA-256 摘要（用于配方恢复校验，避免仅凭文件名或形状复用）。"""
    target = Path(str(path))
    hasher = hashlib.sha256()
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def build_axis_signatures(core: SourceCore) -> Tuple[Dict[str, Any], ...]:
    """提取数据源各轴的稳定校验签名（角色、长度、单位、首末值）。"""
    sigs: List[Dict[str, Any]] = []
    for role in ("X", "Y", "E"):
        arr = np.asarray(core.coords.get(role, ()), dtype=float).reshape(-1)
        sigs.append(
            {
                "role": role,
                "length": int(arr.size),
                "unit": honest_axis_unit(core, role),
                "first": float(arr[0]) if arr.size else 0.0,
                "last": float(arr[-1]) if arr.size else 0.0,
            }
        )
    if core.has_scan_axis:
        t_arr = np.asarray(core.coords.get("delay", ()), dtype=float).reshape(-1)
        sigs.append(
            {
                "role": "T",
                "length": int(t_arr.size),
                "unit": honest_axis_unit(core, "T"),
                "first": float(t_arr[0]) if t_arr.size else 0.0,
                "last": float(t_arr[-1]) if t_arr.size else 0.0,
            }
        )
    return tuple(sigs)


def source_core_from_prepared_dataset(
    prepared: PreparedDatasetResult,
    *,
    source_path: Path,
) -> SourceCore:
    """把外部读取器返回的 ``PreparedDatasetResult`` 转为宿主标准 ``SourceCore``。"""
    raw = np.array(prepared.array, dtype=np.float32, copy=True)
    if raw.ndim == 3:
        has_scan = False
        nx, ny, ne = raw.shape
        nt = 1
    elif raw.ndim == 4:
        has_scan = True
        nx, ny, ne, nt = raw.shape
    else:
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"数据读取器 {prepared.reader_id} 返回的数组必须是 3D 或 4D，收到 {raw.ndim}D。",
        )
    axes_list = list(prepared.axes or ())
    while len(axes_list) < 3:
        idx = len(axes_list)
        size = (nx, ny, ne)[idx]
        axes_list.append(
            AxisSpec(
                role=("X", "Y", "E")[idx],
                label=("X", "Y", "E")[idx],
                unit="",
                values=np.arange(size, dtype=np.float64),
                is_monotonic=True,
                is_uniform=True,
            )
        )
    x_spec, y_spec, e_spec = axes_list[0], axes_list[1], axes_list[2]
    if (not raw.size or len(axes_list) != 3
            or any(axis.role.upper() != role or np.shape(axis.values) != (length,)
                   or not np.isfinite(axis.values).all()
                   for role, axis, length in zip(("X", "Y", "E"), axes_list, raw.shape))):
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"数据读取器 {prepared.reader_id} 必须按 X/Y/E 提供与数组形状 {(nx, ny, ne)} 对应的有效坐标。",
        )
    if prepared.scan is not None and (not has_scan or prepared.scan.frame_count != nt
                                      or np.shape(prepared.scan.values) != (nt,)
                                      or not np.isfinite(prepared.scan.values).all()):
        raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, "读取器返回的扫描轴与帧序列不一致。")

    candidates: Dict[str, np.ndarray] = {
        "kx": np.array(x_spec.values, dtype=np.float64, copy=True),
        "ky": np.array(y_spec.values, dtype=np.float64, copy=True),
        "energy": np.array(e_spec.values, dtype=np.float64, copy=True),
    }
    coord_keys: Dict[str, Optional[str]] = {"X": "kx", "Y": "ky", "E": "energy"}
    coord_units: Dict[str, Optional[str]] = {
        "X": str(x_spec.unit or "") or None,
        "Y": str(y_spec.unit or "") or None,
        "E": str(e_spec.unit or "") or None,
    }
    axis_roles: Dict[str, Optional[int]] = {"X": 0, "Y": 1, "E": 2}
    if has_scan:
        if prepared.scan is not None:
            candidates["delay"] = np.array(prepared.scan.values, dtype=np.float64, copy=True)
            coord_units["T"] = str(prepared.scan.unit or "") or None
            scan_kind = str(prepared.scan.scan_type or SCAN_UNKNOWN)
            scan_name = str(prepared.scan.label or "T")
        else:
            candidates["delay"] = np.arange(nt, dtype=np.float64)
            coord_units["T"] = None
            scan_kind = SCAN_UNKNOWN
            scan_name = "T"
        coord_keys["T"] = "delay"
        axis_roles["T"] = 3
        role_order = ("X", "Y", "E", "T")
    else:
        scan_kind = "unknown"
        scan_name = ""
        role_order = ("X", "Y", "E")

    assignment = AxisAssignment(
        array_key=str(prepared.dataset_key or "data"),
        original_shape=tuple(int(v) for v in raw.shape),
        axis_roles=axis_roles,
        role_order=list(role_order),
        coord_keys=coord_keys,
        coord_units=coord_units,
        scan_kind=scan_kind,
        scan_name=scan_name,
        manual=False,
    )
    return SourceCore.apply_assignment(
        raw,
        assignment,
        candidates=candidates,
        automatic=assignment.clone(),
    )


@dataclass(frozen=True)
class DataReaderEntry:
    reader_id: str
    display_name: str
    owner_plugin_id: str
    version: str
    extensions: Tuple[str, ...]
    description: str = ""
    priority: int = 0
    is_builtin: bool = False
    available: bool = True
    unavailable_reason: str = ""

    def matches_suffix(self, path: Path) -> bool:
        if not self.extensions:
            return True
        suffix = path.suffix.lower()
        return suffix in {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in self.extensions}

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reader_id": self.reader_id,
            "display_name": self.display_name,
            "owner_plugin_id": self.owner_plugin_id,
            "version": self.version,
            "extensions": list(self.extensions),
            "description": self.description,
            "priority": self.priority,
            "is_builtin": self.is_builtin,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
        }


def _builtin_npz_handler(request: Mapping[str, Any], **_kwargs: Any) -> Any:
    action = str(request.get("action") or "read")
    target = Path(str(request.get("path") or ""))
    if action == "probe":
        can = target.suffix.lower() == ".npz" and target.is_file()
        datasets = (DatasetCandidate(dataset_key="default", display_name=target.stem),) if can else ()
        return ReaderProbeResult(BUILTIN_NPZ_READER_ID, "NPZ 数据文件", can, priority=10, datasets=datasets)
    if action == "list_datasets":
        return (DatasetCandidate(dataset_key="default", display_name=target.stem),)
    core = load_npz_core(target)
    return {"core": core, "dataset_key": "default", "display_name": target.stem, "temp_paths": []}


def _builtin_mat_handler(request: Mapping[str, Any], *, storage=None, **_kwargs: Any) -> Any:
    action = str(request.get("action") or "read")
    target = Path(str(request.get("path") or ""))
    if action == "probe":
        can = target.suffix.lower() == ".mat" and target.is_file()
        datasets = (DatasetCandidate(dataset_key="default", display_name=target.stem),) if can else ()
        return ReaderProbeResult(BUILTIN_MAT_READER_ID, "MAT 数据文件", can, priority=10, datasets=datasets)
    if action == "list_datasets":
        return (DatasetCandidate(dataset_key="default", display_name=target.stem),)
    core, converted = load_mat_core(target, storage=storage)
    return {
        "core": core,
        "dataset_key": "default",
        "display_name": target.stem,
        "temp_paths": [converted.parent],
    }


class DataReaderCatalog:
    """统一数据读取器目录（桥接内置 NPZ/MAT 与第三方 ``ext.data_readers``）。"""

    def __init__(self, ctx: Any = None, *, storage=None) -> None:
        self._ctx = ctx
        self._storage = storage
        self._registered = False
        self._builtins: Tuple[DataReaderEntry, ...] = (
            DataReaderEntry(
                reader_id=BUILTIN_NPZ_READER_ID,
                display_name="NPZ 数据文件",
                owner_plugin_id="builtin.data",
                version="1.0",
                extensions=(".npz",),
                description="BandScope 标准 NumPy 压缩数据体",
                priority=10,
                is_builtin=True,
            ),
            DataReaderEntry(
                reader_id=BUILTIN_MAT_READER_ID,
                display_name="MAT 数据文件",
                owner_plugin_id="builtin.data",
                version="1.0",
                extensions=(".mat",),
                description="MATLAB MAT 数据体",
                priority=10,
                is_builtin=True,
            ),
        )

    def register_with_kernel(self, ctx: Any = None) -> None:
        if ctx is not None:
            self._ctx = ctx
        if self._ctx is None or self._registered:
            return
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return
        ext.define_point(
            EXT_DATA_READERS,
            version=READER_POINT_VERSION,
            description="数据文件格式探测、多数据集枚举与只读数据源读取器",
        )
        ext.register(
            EXT_DATA_READERS,
            BUILTIN_NPZ_READER_ID,
            _builtin_npz_handler,
            version="1.0",
            accepts=">=1,<2",
            entry="npz",
            display_name="NPZ 数据文件",
            description="BandScope 标准 NumPy 压缩数据体",
            metadata={"extensions": [".npz"], "priority": 10, "is_builtin": True},
        )
        ext.register(
            EXT_DATA_READERS,
            BUILTIN_MAT_READER_ID,
            partial(_builtin_mat_handler, storage=self._storage),
            version="1.0",
            accepts=">=1,<2",
            entry="mat",
            display_name="MAT 数据文件",
            description="MATLAB MAT 数据体",
            metadata={"extensions": [".mat"], "priority": 10, "is_builtin": True},
        )
        self._registered = True

    def list_readers(self, *, available_only: bool = False) -> Tuple[DataReaderEntry, ...]:
        items: List[DataReaderEntry] = list(self._builtins)
        builtin_ids = {item.reader_id for item in self._builtins}
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is not None:
            try:
                descs = ext.list(EXT_DATA_READERS, available_only=False)
            except Exception:
                descs = ()
            for desc in descs:
                cid = str(getattr(desc, "contribution_id", "") or "")
                if not cid or cid in builtin_ids:
                    continue
                meta = dict(getattr(desc, "metadata", None) or {})
                raw_exts = meta.get("extensions") or ()
                exts = tuple(
                    (str(e).lower() if str(e).startswith(".") else f".{str(e).lower()}")
                    for e in raw_exts
                    if str(e).strip()
                )
                items.append(
                    DataReaderEntry(
                        reader_id=cid,
                        display_name=str(getattr(desc, "display_name", "") or cid),
                        owner_plugin_id=str(getattr(desc, "owner_plugin_id", "") or ""),
                        version=str(getattr(desc, "version", "1.0") or "1.0"),
                        extensions=exts,
                        description=str(getattr(desc, "description", "") or ""),
                        priority=int(meta.get("priority", 0)),
                        is_builtin=False,
                        available=bool(getattr(desc, "available", True)),
                        unavailable_reason=str(getattr(desc, "unavailable_reason", "") or ""),
                    )
                )
        if available_only:
            items = [item for item in items if item.available]
        return tuple(items)

    def get_reader(self, reader_id: str) -> Optional[DataReaderEntry]:
        rid = str(reader_id or "").strip()
        for item in self.list_readers(available_only=False):
            if item.reader_id == rid:
                return item
        return None

    def file_dialog_filters(self) -> str:
        """生成统一打开对话框的格式过滤器字符串（内置 + 可用外部读取器）。"""
        readers = self.list_readers(available_only=True)
        all_patterns: List[str] = []
        parts: List[str] = []
        for reader in readers:
            pats = [f"*{ext}" for ext in reader.extensions]
            for pat in pats:
                if pat not in all_patterns:
                    all_patterns.append(pat)
            if pats:
                parts.append(f"{reader.display_name} ({' '.join(pats)})")
        header = f"所有支持的数据文件 ({' '.join(all_patterns)})" if all_patterns else "所有文件 (*.*)"
        return ";;".join([header] + parts + ["所有文件 (*.*)"])

    def bind_reader(self, reader_id: str):
        if reader_id in (BUILTIN_NPZ_READER_ID, BUILTIN_MAT_READER_ID):
            return None
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            raise BandScopeError(ErrorCode.PLUGIN_PROVIDER_MISSING, f"无法解析读取器 {reader_id}")
        return ext.resolve(EXT_DATA_READERS, reader_id)

    def _invoke_reader(self, entry: DataReaderEntry, request: Mapping[str, Any], *, handle=None) -> Any:
        if entry.is_builtin:
            if entry.reader_id == BUILTIN_NPZ_READER_ID:
                return _builtin_npz_handler(request)
            if entry.reader_id == BUILTIN_MAT_READER_ID:
                return _builtin_mat_handler(request, storage=self._storage)
        if handle is None:
            handle = self.bind_reader(entry.reader_id)
        result = handle.invoke(dict(request))
        if not handle.is_valid():
            raise BandScopeError(ErrorCode.STALE_INSTANCE, f"读取器 {entry.reader_id} 在读取期间已被替换。")
        return result

    def probe_file(self, path: str | Path) -> List[ReaderProbeResult]:
        """探测能读取该文件的全部可用读取器（按优先级降序返回）。"""
        target = Path(str(path))
        matches: List[ReaderProbeResult] = []
        for entry in self.list_readers(available_only=True):
            if not entry.matches_suffix(target):
                continue
            try:
                raw = self._invoke_reader(entry, {"action": "probe", "path": str(target)})
            except Exception:
                continue
            if isinstance(raw, ReaderProbeResult):
                probe = raw
            elif isinstance(raw, Mapping):
                raw_ds = raw.get("datasets") or ()
                ds_list = tuple(
                    item if isinstance(item, DatasetCandidate) else DatasetCandidate(
                        dataset_key=str(item.get("dataset_key") or item.get("key") or ""),
                        display_name=str(item.get("display_name") or item.get("name") or item.get("dataset_key") or ""),
                        shape=tuple(int(v) for v in (item.get("shape") or ())),
                        dims=tuple(str(v) for v in (item.get("dims") or ())),
                        metadata=dict(item.get("metadata") or {}),
                    )
                    for item in raw_ds
                    if isinstance(item, (DatasetCandidate, Mapping))
                )
                probe = ReaderProbeResult(
                    reader_id=entry.reader_id,
                    display_name=entry.display_name,
                    can_read=bool(raw.get("can_read", False)),
                    priority=int(raw.get("priority", entry.priority)),
                    datasets=ds_list,
                    reason=str(raw.get("reason") or ""),
                )
            elif isinstance(raw, bool):
                probe = ReaderProbeResult(entry.reader_id, entry.display_name, raw, priority=entry.priority)
            else:
                continue
            if probe.can_read and probe.reader_id == entry.reader_id:
                matches.append(probe)
        matches.sort(key=lambda item: (-item.priority, item.reader_id))
        return matches

    def list_datasets(
        self, path: str | Path, *, reader_id: Optional[str] = None
    ) -> Tuple[str, Tuple[DatasetCandidate, ...]]:
        """枚举文件内的独立数据集列表（返回选用的 reader_id 与候选数据集）。"""
        target = Path(str(path))
        entry: Optional[DataReaderEntry] = None
        if reader_id:
            entry = self.get_reader(reader_id)
            if entry is None or not entry.available:
                raise BandScopeError(
                    ErrorCode.PLUGIN_PROVIDER_MISSING,
                    f"数据读取器 {reader_id} 未安装或不可用。",
                )
        else:
            matches = self.probe_file(target)
            if not matches:
                raise BandScopeError(
                    ErrorCode.UNSUPPORTED_FORMAT,
                    f"没有可用的读取器支持文件：{target.name}",
                )
            if len(matches) > 1:
                raise BandScopeError(
                    ErrorCode.CONFIRMATION_REQUIRED,
                    f"多个读取器均匹配文件 {target.name}，请明确选择读取器："
                    + "、".join(item.reader_id for item in matches),
                    details={"readers": [m.to_dict() for m in matches]},
                )
            entry = self.get_reader(matches[0].reader_id)
            if matches[0].datasets:
                return matches[0].reader_id, matches[0].datasets
        if entry is None or not entry.available:
            raise BandScopeError(ErrorCode.PLUGIN_PROVIDER_MISSING, "读取器已失效，请重新选择。")
        raw = self._invoke_reader(entry, {"action": "list_datasets", "path": str(target)})
        candidates: List[DatasetCandidate] = []
        for item in raw or ():
            if isinstance(item, DatasetCandidate):
                candidates.append(item)
            elif isinstance(item, Mapping):
                key = str(item.get("dataset_key") or item.get("key") or "")
                candidates.append(
                    DatasetCandidate(
                        dataset_key=key,
                        display_name=str(item.get("display_name") or item.get("name") or key),
                        shape=tuple(int(v) for v in (item.get("shape") or ())),
                        dims=tuple(str(v) for v in (item.get("dims") or ())),
                        metadata=dict(item.get("metadata") or {}),
                    )
                )
        return entry.reader_id, tuple(candidates)

    def read_dataset(
        self,
        path: str | Path,
        *,
        reader_id: str,
        dataset_key: str = "default",
        reader_params: Optional[Mapping[str, Any]] = None,
        expected_version: Optional[str] = None,
        handle: Any = None,
    ) -> Tuple[SourceCore, SourceProvenanceSpec, str, List[Path]]:
        """调用指定读取器读取单个数据集并生成带校验签名的 ``SourceCore`` 与 ``SourceProvenanceSpec``。"""
        target = Path(str(path))
        entry = self.get_reader(reader_id)
        if entry is None or not entry.available:
            raise BandScopeError(
                ErrorCode.PLUGIN_PROVIDER_MISSING,
                f"数据读取器 {reader_id} 未安装或不可用。",
            )
        if entry.is_builtin and dataset_key != "default":
            raise BandScopeError(ErrorCode.INVALID_PARAMS, f"读取器 {reader_id} 不支持数据集 {dataset_key}。")
        if expected_version and entry.version != expected_version:
            raise BandScopeError(
                ErrorCode.INPUT_UNAVAILABLE,
                f"读取器 {reader_id} 版本为 {entry.version}，配方需要 {expected_version}。",
            )
        digest = compute_file_digest(target) if target.is_file() else ""
        params = copy.deepcopy(dict(reader_params or {}))
        reader_params_identity(params)
        raw = self._invoke_reader(
            entry,
            {
                "action": "read",
                "path": str(target),
                "dataset_key": str(dataset_key or "default"),
                "params": copy.deepcopy(params),
            },
            handle=handle,
        )
        temp_paths: List[Path] = []
        if not entry.is_builtin:
            # 读取器只能补充未明确指定的字段，不能偷偷返回其他数据集或冒用另一提供者。
            for key, expected in (("reader_id", entry.reader_id), ("reader_version", entry.version),
                                  ("dataset_key", dataset_key), ("file_digest", digest)):
                claimed = raw.get(key) if isinstance(raw, Mapping) else getattr(raw, key, None)
                if claimed and claimed != expected:
                    raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, f"读取器返回的 {key} 与请求不一致。")
        if isinstance(raw, PreparedDatasetResult):
            core = source_core_from_prepared_dataset(raw, source_path=target)
            display_name = raw.display_name or f"{target.stem}:{dataset_key}"
            resolved_key = raw.dataset_key or str(dataset_key or "default")
            used_params = {**params, **copy.deepcopy(dict(raw.reader_params or {}))}
        elif entry.is_builtin and isinstance(raw, Mapping) and isinstance(raw.get("core"), SourceCore):
            core = raw["core"]
            display_name = str(raw.get("display_name") or target.stem)
            resolved_key = str(raw.get("dataset_key") or dataset_key or "default")
            temp_paths = list(raw.get("temp_paths") or ())
            used_params = params
        elif isinstance(raw, Mapping) and raw.get("array") is not None:
            prepared = PreparedDatasetResult(
                array=np.asarray(raw["array"]),
                axes=tuple(raw.get("axes") or ()),
                scan=raw.get("scan"),
                dataset_key=str(raw.get("dataset_key") or dataset_key or "default"),
                display_name=str(raw.get("display_name") or f"{target.stem}:{dataset_key}"),
                reader_id=entry.reader_id,
                reader_version=entry.version,
                reader_params={**params, **copy.deepcopy(dict(raw.get("reader_params") or {}))},
                file_digest=digest,
                metadata=dict(raw.get("metadata") or {}),
            )
            core = source_core_from_prepared_dataset(prepared, source_path=target)
            display_name = prepared.display_name
            resolved_key = prepared.dataset_key
            used_params = dict(prepared.reader_params)
        else:
            raise BandScopeError(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"读取器 {entry.reader_id} 返回了无法识别的结果对象。",
            )
        try:
            reader_params_identity(used_params)
            provenance = SourceProvenanceSpec(
                reader_id=entry.reader_id,
                reader_version=entry.version,
                dataset_key=resolved_key,
                reader_params=used_params,
                file_path=str(target),
                file_digest=digest,
                shape=tuple(int(v) for v in (core.raw_data.shape if core.has_scan_axis else core.raw_data.shape[:3])),
                axis_signatures=build_axis_signatures(core),
            )
        except Exception:
            for directory in temp_paths:
                cleanup_mat_directory(directory, self._storage)
            raise
        return core, provenance, display_name, temp_paths


__all__ = [
    "BUILTIN_MAT_READER_ID",
    "BUILTIN_NPZ_READER_ID",
    "DataReaderCatalog",
    "DataReaderEntry",
    "READER_POINT_VERSION",
    "build_axis_signatures",
    "compute_file_digest",
    "source_core_from_prepared_dataset",
]
