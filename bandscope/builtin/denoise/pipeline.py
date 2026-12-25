# -*- coding: utf-8 -*-
"""``builtin.denoise`` 的页面级去噪管线服务（纯模型，零 Qt/VTK 导入）。

职责：
- 通过 ``DenoiseMethodCatalog``（``ext.denoise_methods``）统一发现、校验并执行内置 1D/2D/3D/4D 与外部算法；
- 按左侧页面（``page_id``）独立维护与记忆去噪流水线、节点修订号与执行记录；
- 在子页创建时自动锁定完整祖先链的已提交去噪快照，保证应用前已存在子页不变、应用后派生子页继承，且支持级联向上查询与一键同步更新；
- 3D/4D 源体去噪按内容寻址缓存 ``(source_id, data_generation, signature)``，经 ``DenoiseSourceTransform`` 按页面锁定链精准注入；
- 2D/1D 与派生体页面级去噪经 ``apply_page_transform`` 统一执行并按输入指纹缓存。
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
import weakref
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.builtin.denoise.catalog import (
    BUILTIN_ID_TO_NAME,
    BUILTIN_METHOD_IDS,
    DenoiseMethodCatalog,
    DenoiseMethodEntry,
)
from bandscope.contracts.compute import TaskState
from bandscope.contracts.data import DataKind, DataSnapshot, as_readonly
from bandscope.contracts.errors import BandScopeError, ErrorCode, StalePluginInstanceError
from bandscope.processing import denoise_config
from bandscope.processing.denoise_engines import DenoiseEngines

PIPELINE_SERVICE_ID = "builtin.denoise.pipeline"
DEFAULT_PAGE_ID = "__default__"

# 支持去噪的内置页面类型分类
_PAGE_KINDS_2D = frozenset(
    {
        "builtin:axis_integral",
        "builtin:axis_integral_crop",
        "builtin:path_slice",
        "builtin:generic_map2d",
        "axis_integral",
        "axis_integral_crop",
        "path_slice",
        "generic_map2d",
    }
)
_PAGE_KINDS_1D = frozenset(
    {
        "builtin:edc_curve",
        "builtin:slice_dos",
        "builtin:energy_dos",
        "builtin:generic_curve",
        "builtin:curve_comparison_1d",
        "builtin:log_curve_1d",
        "builtin:generic_curves",
        "edc_curve",
        "slice_dos",
        "energy_dos",
        "generic_curve",
        "curve_comparison_1d",
        "log_curve_1d",
        "generic_curves",
    }
)
_PAGE_KINDS_HOME = frozenset({"builtin:home", "home"})
_PAGE_KINDS_SECOND_DERIVATIVE = frozenset({"builtin:second_derivative", "second_derivative"})


def _home_params_is_2d_slice(params: Mapping[str, Any]) -> bool:
    if not isinstance(params, Mapping):
        return False
    slice_axis = params.get("slice_axis")
    slice_index = params.get("slice_index")
    info = params.get("slice_info")
    if isinstance(info, Mapping):
        if slice_axis is None:
            slice_axis = info.get("axis")
        if slice_index is None:
            slice_index = info.get("index")
    return slice_axis is not None and slice_index is not None


def _page_params_of(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _parent_page_id_of(page: Any) -> Optional[str]:
    if page is None:
        return None
    direct = getattr(page, "parent_page_id", None)
    if direct:
        return str(direct)
    params = _page_params_of(page)
    for key in ("source_page_id", "parent_page_id"):
        val = params.get(key)
        if val:
            return str(val)
    for nested_key in ("source_3d", "path_source", "edc_source", "slice_source"):
        nested = params.get(nested_key)
        if isinstance(nested, Mapping):
            val = nested.get("source_page_id")
            if val:
                return str(val)
    return None


def classify_page_denoise_dim(page: Any) -> str:
    """根据 ``PageRecord`` 判定去噪维度类别：'3d' / '2d' / '1d' / 'unsupported'。"""
    if page is None:
        return "unsupported"
    kind = str(getattr(page, "page_kind", "") or "").strip()
    if not kind:
        return "unsupported"
    if kind in _PAGE_KINDS_HOME:
        params = _page_params_of(page)
        return "2d" if _home_params_is_2d_slice(params) else "3d"
    if kind in _PAGE_KINDS_SECOND_DERIVATIVE:
        params = _page_params_of(page)
        if str(params.get("source_view") or "") == "3d":
            return "3d"
        snap = params.get("derivative_snapshot")
        if isinstance(snap, Mapping) and str(snap.get("view") or "") == "3d":
            return "3d"
        return "2d"
    if kind in _PAGE_KINDS_2D:
        return "2d"
    if kind in _PAGE_KINDS_1D:
        return "1d"
    return "unsupported"


def _denoise_task(
    inputs: Mapping[str, Any],
    params: Mapping[str, Any],
    cancel: Any = None,
    progress: Any = None,
) -> Any:
    """模块级后台任务入口：兼容纯内置旧调用与统一目录（内置+外部）逐节点执行。"""
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    if callable(progress):
        progress(0.0, "开始去噪")

    steps = inputs.get("steps")
    catalog = inputs.get("catalog")
    if steps is not None and catalog is not None:
        current = as_readonly(np.asarray(inputs.get("data")))
        axes = tuple(inputs.get("axes") or ())
        scan = inputs.get("scan")
        source_id = str(inputs.get("source_id") or "")
        generation = int(inputs.get("data_generation") or 0)
        total = max(1, len(steps))
        for idx, step in enumerate(steps):
            if cancel is not None:
                checker = getattr(cancel, "raise_if_cancelled", None)
                if callable(checker):
                    checker()
            entry: DenoiseMethodEntry = step["entry"]
            handle = step.get("handle")
            step_params = step.get("params") or {}
            node_id = str(step.get("node_id") or "")
            if callable(progress):
                progress(idx / total, f"执行 {entry.display_name} ({idx + 1}/{total})")
            current = catalog.execute_step(
                entry,
                current,
                step_params,
                handle=handle,
                axes=axes,
                scan=scan,
                cancel=cancel,
                progress=progress,
                source_id=source_id,
                data_generation=generation,
                node_id=node_id,
            )
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        if callable(progress):
            progress(1.0, "去噪完成")
        return current

    result = DenoiseEngines.apply_pipeline(
        inputs.get("data"),
        inputs.get("methods") or (),
        allowed_ndims=(1, 2, 3, 4),
    )
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    if callable(progress):
        progress(1.0, "去噪完成")
    return result


def active_methods_from_nodes(
    nodes: Any, *, catalog: Optional[DenoiseMethodCatalog] = None
) -> List[Dict[str, Any]]:
    """从规范化节点导出启用的方法规格（禁用节点与 None 不参与计算）。"""
    active: List[Dict[str, Any]] = []
    for node in nodes or ():
        if not isinstance(node, Mapping):
            continue
        if not bool(node.get("enabled", True)):
            continue
        method_id = str(node.get("method_id") or "").strip()
        label = node.get("label") or node.get("method") or node.get("name") or method_id
        if label is None or str(label).strip() == "None":
            continue
        entry = catalog.get_method(method_id or str(label)) if catalog is not None else None
        if entry is not None:
            active.append(
                {
                    "id": str(node.get("id") or ""),
                    "label": entry.legacy_name if entry.is_builtin else entry.display_name,
                    "method_id": entry.method_id,
                    "provider_plugin_id": entry.owner_plugin_id,
                    "method_version": entry.version,
                    "param_version": entry.param_version,
                    "params": copy.deepcopy(dict(node.get("params") or {})),
                }
            )
            continue
        try:
            canonical = denoise_config.canonical_method_name(str(label))
        except ValueError:
            active.append(
                {
                    "id": str(node.get("id") or ""),
                    "label": str(label),
                    "method_id": method_id or str(label),
                    "provider_plugin_id": str(node.get("provider_plugin_id") or ""),
                    "method_version": str(node.get("method_version") or ""),
                    "param_version": str(node.get("param_version") or "1"),
                    "params": copy.deepcopy(dict(node.get("params") or {})),
                    "missing": True,
                }
            )
            continue
        if canonical == "None":
            continue
        active.append(
            {
                "id": str(node.get("id") or ""),
                "label": canonical,
                "method_id": BUILTIN_METHOD_IDS.get(canonical, ""),
                "provider_plugin_id": "builtin.denoise",
                "method_version": "1.0",
                "param_version": "1",
                "params": copy.deepcopy(dict(node.get("params") or {})),
            }
        )
    return active


def _is_external_like_spec(spec: Mapping[str, Any], name: str) -> bool:
    method_id = str(spec.get("method_id") or "").strip()
    if method_id and (":" in method_id or "." in method_id):
        return True
    if str(spec.get("provider_plugin_id") or "").strip():
        return True
    if ":" in name:
        return True
    return False


def _normalize_pipeline_nodes(
    nodes: Any,
    catalog: DenoiseMethodCatalog,
    *,
    legacy_controls: Optional[Mapping[str, Any]] = None,
    preserve_unknown: bool = False,
) -> List[Dict[str, Any]]:
    if legacy_controls is None:
        legacy_controls = {}
    if not isinstance(legacy_controls, Mapping):
        raise ValueError("legacy_controls 必须是键值映射。")

    normalized: List[Dict[str, Any]] = []
    used_ids: set = set()
    for index, spec in enumerate(nodes or (), start=1):
        try:
            if isinstance(spec, Mapping):
                raw_method_id = str(spec.get("method_id") or "").strip()
                raw_name = spec.get("label") or spec.get("method") or spec.get("name") or raw_method_id
                if raw_name is None or not str(raw_name).strip():
                    raise ValueError("去噪方法规格缺少 label、method、name 或 method_id。")
                name = str(raw_name).strip()
                params = spec.get("params")
                if params is not None and not isinstance(params, Mapping):
                    raise ValueError("参数必须是键值映射。")
                node_id = spec.get("id", spec.get("node_id"))
                enabled = bool(spec.get("enabled", True))
                saved_param_version = str(spec.get("param_version") or "").strip() or None
                saved_provider = str(spec.get("provider_plugin_id") or "").strip()
                saved_method_ver = str(spec.get("method_version") or "").strip()
            else:
                if not isinstance(spec, str):
                    raise ValueError(f"去噪方法名称必须是字符串，收到 {type(spec).__name__}。")
                raw_method_id = ""
                name = spec.strip()
                params = None
                node_id = None
                enabled = True
                saved_param_version = None
                saved_provider = ""
                saved_method_ver = ""

            if name == "None":
                continue

            entry = catalog.get_method(raw_method_id) if raw_method_id else None
            if entry is None:
                entry = catalog.get_method(name)

            nid = str(node_id) if node_id not in (None, "") else uuid.uuid4().hex
            while nid in used_ids:
                nid = uuid.uuid4().hex
            used_ids.add(nid)

            if entry is not None:
                merged: Dict[str, Any] = entry.schema.defaults()
                if entry.is_builtin:
                    legacy_key = denoise_config._METHOD_LEGACY_CONTROL_KEYS.get(entry.legacy_name)
                    if legacy_key and isinstance(legacy_controls.get(legacy_key), Mapping):
                        merged.update(copy.deepcopy(dict(legacy_controls[legacy_key])))
                if isinstance(params, Mapping):
                    merged.update(copy.deepcopy(dict(params)))
                if not entry.available and preserve_unknown:
                    canonical_params = merged
                else:
                    if not entry.is_builtin:
                        res = entry.schema.validate(merged, source_version=saved_param_version)
                        if not res.ok:
                            if preserve_unknown:
                                canonical_params = copy.deepcopy(dict(params or {}))
                            else:
                                raise ValueError(res.error_message)
                        else:
                            canonical_params = res.params
                    else:
                        canonical_params = merged
                node_dict: Dict[str, Any] = {
                    "id": nid,
                    "label": entry.legacy_name if entry.is_builtin else entry.display_name,
                    "method_id": entry.method_id,
                    "provider_plugin_id": entry.owner_plugin_id,
                    "method_version": entry.version,
                    "param_version": entry.param_version,
                    "params": canonical_params,
                    "enabled": enabled,
                }
                normalized.append(node_dict)
                continue

            if isinstance(spec, Mapping) and _is_external_like_spec(spec, name):
                mid = raw_method_id or name
                inferred_provider = saved_provider or (mid.split(":", 1)[0] if ":" in mid else "")
                normalized.append(
                    {
                        "id": nid,
                        "label": name,
                        "method_id": mid,
                        "provider_plugin_id": inferred_provider,
                        "method_version": saved_method_ver,
                        "param_version": saved_param_version or "1",
                        "params": copy.deepcopy(dict(params or {})),
                        "enabled": enabled,
                    }
                )
                continue

            raise ValueError(f"未知去噪方法：{name!r}。")
        except ValueError as exc:
            raise ValueError(f"第 {index} 个去噪节点无效：{exc}") from exc
    return normalized


def _canonical_signature(
    steps: Sequence[Mapping[str, Any]], skipped: Sequence[Mapping[str, Any]] = ()
) -> str:
    if not skipped and all(
        str(item.get("provider_plugin_id") or "builtin.denoise") == "builtin.denoise"
        and not item.get("missing")
        for item in steps
    ):
        return repr(list(steps))
    payload = {
        "steps": [
            {
                "id": str(item.get("id") or item.get("node_id") or ""),
                "method_id": str(item.get("method_id") or item.get("label") or ""),
                "provider_plugin_id": str(item.get("provider_plugin_id") or ""),
                "method_version": str(item.get("method_version") or ""),
                "param_version": str(item.get("param_version") or "1"),
                "params": item.get("params") or {},
            }
            for item in steps
        ],
        "skipped": [str(item.get("node_id") or "") for item in skipped],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


_EMPTY_SIGNATURE = _canonical_signature(())


def _state_text(value: Any) -> str:
    if isinstance(value, TaskState):
        return value.value
    return str(getattr(value, "value", value) or "")


def _array_fingerprint(array: np.ndarray) -> str:
    arr = np.ascontiguousarray(np.asarray(array, dtype=np.float32))
    hasher = hashlib.blake2b(digest_size=16)
    hasher.update(repr(arr.shape).encode("utf-8"))
    hasher.update(arr.tobytes())
    return hasher.hexdigest()


@dataclass
class _PageDenoiseState:
    """单个页面的独立去噪状态与创建时锁定的祖先链快照。"""

    page_id: str
    nodes: List[Dict[str, Any]] = field(default_factory=list)
    active_methods: List[Dict[str, Any]] = field(default_factory=list)
    node_revision: int = 0
    signature: str = _EMPTY_SIGNATURE
    committed_signature: str = _EMPTY_SIGNATURE
    committed_nodes: List[Dict[str, Any]] = field(default_factory=list)
    committed_active_methods: List[Dict[str, Any]] = field(default_factory=list)
    state: str = "idle"
    message: str = ""
    result: Optional[np.ndarray] = None
    execution_record: Optional[Dict[str, Any]] = None
    active_request: Optional[Dict[str, Any]] = None
    active_handle: Any = None
    task_id: str = ""
    target_source_id: str = ""
    target_generation: int = -1
    #: 创建时锁定的祖先快照链：[直接父页, 祖父页, ..., 根页]
    locked_ancestors: List[Dict[str, Any]] = field(default_factory=list)
    lineage_initialized: bool = False


class SourceDenoisePipeline:
    """页面级去噪管线服务（注册为 ``builtin.denoise.pipeline``）。"""

    def __init__(
        self,
        ctx: Any = None,
        *,
        plugin_id: str = "builtin.denoise",
        data_service: Any = None,
        compute_service: Any = None,
        catalog: Optional[DenoiseMethodCatalog] = None,
    ) -> None:
        self._ctx = ctx
        self._plugin_id = str(plugin_id or "builtin.denoise")
        self._fixed_data = data_service
        self._fixed_compute = compute_service
        self._catalog = catalog if catalog is not None else DenoiseMethodCatalog(ctx)
        self._lock = threading.RLock()
        self._closed = False
        self._pages: Dict[str, _PageDenoiseState] = {
            DEFAULT_PAGE_ID: _PageDenoiseState(page_id=DEFAULT_PAGE_ID)
        }
        self._active_page_id: Optional[str] = None
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        # 3D/4D 源体内容寻址缓存：(source_id, data_generation, combined_signature) -> ndarray
        self._cache: Dict[Tuple[str, int, str], np.ndarray] = {}
        self._cache_records: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        # 2D/1D 页面后处理缓存：(page_id, input_fingerprint, signature) -> ndarray
        self._page_cache: Dict[Tuple[str, str, str], np.ndarray] = {}
        self._request_seq = 0
        self._stale_discarded = 0
        self._widgets: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._catalog_unsub = self._catalog.add_listener(self._on_catalog_changed)

    def register_catalog(self) -> None:
        """在插件激活时向内核扩展目录定义 ``ext.denoise_methods`` 并注册内置算法。"""
        self._catalog.register_with_kernel()

    @property
    def catalog(self) -> DenoiseMethodCatalog:
        return self._catalog

    def list_methods(
        self,
        *,
        available_only: bool = False,
        page_dim: Optional[str] = None,
        has_4d: bool = False,
    ) -> List[Dict[str, Any]]:
        """返回统一去噪方法目录（内置 + 外部贡献），支持按维度筛选。"""
        return [
            entry.to_dict()
            for entry in self._catalog.list_methods(
                available_only=available_only, page_dim=page_dim, has_4d=has_4d
            )
        ]

    def _on_catalog_changed(self, event: Mapping[str, Any]) -> None:
        if self._closed:
            return
        self._emit("catalog_changed", {"catalog_event": dict(event)})

    # ------------------------------------------------------------------ 生命周期
    def health_check(self) -> bool:
        return not self._closed

    def close(self) -> None:
        handles_to_cancel: List[Any] = []
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for pstate in self._pages.values():
                if pstate.active_handle is not None:
                    handles_to_cancel.append(pstate.active_handle)
                pstate.active_handle = None
                pstate.active_request = None
                pstate.result = None
                pstate.execution_record = None
            self._pages.clear()
            self._active_page_id = None
            self._listeners.clear()
            self._cache.clear()
            self._cache_records.clear()
            self._page_cache.clear()
            widgets = list(self._widgets)
            self._widgets.clear()
            unsub = self._catalog_unsub
            self._catalog_unsub = lambda: None
        try:
            unsub()
        except Exception:
            pass
        for handle in handles_to_cancel:
            try:
                handle.cancel()
            except Exception:
                pass
        for widget in widgets:
            try:
                widget.dispose()
            except Exception:
                pass

    def _guard(self) -> None:
        if self._closed:
            raise StalePluginInstanceError("去噪管线服务已停用。")

    def register_widget(self, widget: Any) -> None:
        if self._closed:
            return
        try:
            self._widgets.add(widget)
        except TypeError:
            pass

    def add_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        self._guard()
        if not callable(callback):
            raise TypeError("listener 必须是可调用对象。")
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    # ------------------------------------------------------------------ 依赖服务
    def _data_service(self) -> Any:
        if self._fixed_data is not None:
            return self._fixed_data
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service("core.data", required=False)
        except Exception:
            return None

    def _compute_service(self) -> Any:
        if self._fixed_compute is not None:
            return self._fixed_compute
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service("core.compute", required=False)
        except Exception:
            return None

    def _workspace_service(self) -> Any:
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service("core.workspace", required=False)
        except Exception:
            return None

    def _canvas_service(self) -> Any:
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service("core.canvas", required=False)
        except Exception:
            return None

    # ------------------------------------------------------------------ 页面管理与上下文
    def _get_page_record(self, page_id: str) -> Any:
        if not page_id or page_id == DEFAULT_PAGE_ID:
            return None
        workspace = self._workspace_service()
        if workspace is None:
            return None
        try:
            return workspace.get_page(str(page_id))
        except Exception:
            return None

    def _source_has_4d(self, source_id: Optional[str]) -> bool:
        data = self._data_service()
        if data is not None:
            try:
                sources = data.list_sources() or ()
                for rec in sources:
                    if source_id and str(getattr(rec, "source_id", "")) != str(source_id):
                        continue
                    shape = tuple(getattr(rec, "shape", ()) or ())
                    if len(shape) == 4 and int(shape[3]) > 1:
                        return True
                    if source_id:
                        return False
            except Exception:
                pass
        workspace = self._workspace_service()
        if workspace is not None:
            try:
                for rec in workspace.list_sources() or ():
                    if source_id and str(getattr(rec, "source_id", "")) != str(source_id):
                        continue
                    shape = tuple(getattr(rec, "shape", ()) or ())
                    if len(shape) == 4 and int(shape[3]) > 1:
                        return True
                    if source_id:
                        return False
            except Exception:
                pass
        # 若数据源无 list_sources，仅检查当前已缓存结果维度，绝不在查询元数据期间抓取全量体
        with self._lock:
            for pstate in self._pages.values():
                if pstate.result is not None and np.asarray(pstate.result).ndim == 4:
                    return int(pstate.result.shape[3]) > 1
        return False

    def _resolve_active_page_id_locked(self) -> str:
        if self._active_page_id:
            return self._active_page_id
        workspace = self._workspace_service()
        if workspace is not None:
            try:
                view = workspace.active_view()
                if view is not None and getattr(view, "page_id", None):
                    return str(view.page_id)
            except Exception:
                pass
            try:
                active_page = getattr(workspace, "active_page", None)
                if callable(active_page):
                    page = active_page()
                    if page is not None and getattr(page, "page_id", None):
                        return str(page.page_id)
            except Exception:
                pass
        return DEFAULT_PAGE_ID

    def _resolve_page_id(self, page_id: Optional[str] = None) -> str:
        if page_id is not None and str(page_id).strip():
            return str(page_id).strip()
        with self._lock:
            return self._resolve_active_page_id_locked()

    def _ensure_page_state_locked(self, page_id: str) -> _PageDenoiseState:
        pid = str(page_id or DEFAULT_PAGE_ID)
        state = self._pages.get(pid)
        if state is None:
            state = _PageDenoiseState(page_id=pid)
            self._pages[pid] = state
        return state

    def active_page_id(self) -> Optional[str]:
        with self._lock:
            pid = self._resolve_active_page_id_locked()
            return None if pid == DEFAULT_PAGE_ID else pid

    def page_context(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        """返回页面的去噪维度上下文：``page_dim`` ('3d'/'2d'/'1d'/'unsupported') 与 ``has_4d``。"""
        pid = self._resolve_page_id(page_id)
        if pid == DEFAULT_PAGE_ID:
            has_4d = self._source_has_4d(None)
            return {
                "page_id": pid,
                "page_dim": "3d",
                "has_4d": bool(has_4d),
                "supported": True,
                "title": "",
                "source_id": "",
            }
        page = self._get_page_record(pid)
        if page is None:
            # 工作区存在但查不到记录（如空白视图或已删页）
            workspace = self._workspace_service()
            if workspace is not None:
                return {
                    "page_id": pid,
                    "page_dim": "unsupported",
                    "has_4d": False,
                    "supported": False,
                    "title": "",
                    "source_id": "",
                }
            # 无工作区环境（单测模式）：默认按 3D 对待
            return {
                "page_id": pid,
                "page_dim": "3d",
                "has_4d": bool(self._source_has_4d(None)),
                "supported": True,
                "title": "",
                "source_id": "",
            }
        page_dim = classify_page_denoise_dim(page)
        source_id = str(getattr(page, "source_id", "") or "")
        has_4d = self._source_has_4d(source_id) if page_dim == "3d" else False
        return {
            "page_id": pid,
            "page_kind": str(getattr(page, "page_kind", "") or ""),
            "page_dim": page_dim,
            "has_4d": bool(has_4d),
            "supported": page_dim in ("1d", "2d", "3d"),
            "title": str(getattr(page, "title", "") or ""),
            "source_id": source_id,
        }

    def is_page_supported(self, page_id: Optional[str] = None) -> bool:
        return bool(self.page_context(page_id).get("supported", False))

    def set_active_page(self, page_id: Optional[str]) -> Dict[str, Any]:
        """切换当前聚焦页面并通知 UI 切换到该页记忆的去噪流水线。"""
        if self._closed:
            return {"ok": False, "page_id": None}
        pid = str(page_id).strip() if page_id else None
        if pid:
            self.register_page_lineage(pid)
        with self._lock:
            changed = pid != self._active_page_id
            self._active_page_id = pid
            if pid:
                self._ensure_page_state_locked(pid)
        if changed:
            self._emit("focus_changed", {"page_id": pid})
        return {"ok": True, "page_id": pid, "changed": changed}

    # ------------------------------------------------------------------ 祖先链锁定、查询与级联更新
    def _build_ancestor_snapshot(self, page_id: str) -> Dict[str, Any]:
        ctx = self.page_context(page_id)
        with self._lock:
            pstate = self._ensure_page_state_locked(page_id)
            return {
                "page_id": str(page_id),
                "title": str(ctx.get("title") or page_id),
                "page_kind": ctx.get("page_kind", ""),
                "page_dim": str(ctx.get("page_dim") or "3d"),
                "has_4d": bool(ctx.get("has_4d", False)),
                "nodes": copy.deepcopy(pstate.committed_nodes),
                "signature": str(pstate.committed_signature),
                "source_id": str(pstate.target_source_id or ctx.get("source_id") or ""),
                "data_generation": int(pstate.target_generation),
                "execution_record": copy.deepcopy(pstate.execution_record),
            }

    def register_page_lineage(
        self,
        page_id: str,
        *,
        parent_page_id: Optional[str] = None,
        force: bool = False,
        _visited: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """在页面创建时冻结其完整祖先链的已提交去噪快照（幂等，已初始化不覆盖）。"""
        if self._closed or not page_id or page_id == DEFAULT_PAGE_ID:
            return []
        pid = str(page_id)
        visited = set(_visited or ())
        if pid in visited:
            return []
        visited.add(pid)
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            if pstate.lineage_initialized and not force:
                return copy.deepcopy(pstate.locked_ancestors)

        parent_id = str(parent_page_id).strip() if parent_page_id else None
        if not parent_id:
            page = self._get_page_record(pid)
            parent_id = _parent_page_id_of(page)

        locked: List[Dict[str, Any]] = []
        if parent_id and parent_id != pid and parent_id not in visited:
            parent_ancestors = self.register_page_lineage(parent_id, _visited=visited)
            parent_snap = self._build_ancestor_snapshot(parent_id)
            locked = [parent_snap] + copy.deepcopy(parent_ancestors)

        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            if not pstate.lineage_initialized or force:
                pstate.locked_ancestors = copy.deepcopy(locked)
                pstate.lineage_initialized = True
            return copy.deepcopy(pstate.locked_ancestors)

    def on_page_deleted(self, page_id: str) -> None:
        if self._closed or not page_id:
            return
        pid = str(page_id)
        old_handle = None
        with self._lock:
            pstate = self._pages.pop(pid, None)
            if pstate is not None:
                old_handle = pstate.active_handle
                pstate.active_handle = None
                pstate.active_request = None
            if self._active_page_id == pid:
                self._active_page_id = None
            stale_keys = [key for key in self._page_cache if key[0] == pid]
            for key in stale_keys:
                self._page_cache.pop(key, None)
        if old_handle is not None:
            try:
                old_handle.cancel()
            except Exception:
                pass

    def ancestor_chain(self, page_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """返回 ``[level0_self, level1_parent_locked, level2_grandparent_locked, ...]``。"""
        pid = self._resolve_page_id(page_id)
        if pid != DEFAULT_PAGE_ID:
            self.register_page_lineage(pid)
        ctx = self.page_context(pid)
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            chain: List[Dict[str, Any]] = [
                {
                    "level": 0,
                    "page_id": pid,
                    "title": str(ctx.get("title") or "当前页"),
                    "page_dim": str(ctx.get("page_dim") or "3d"),
                    "has_4d": bool(ctx.get("has_4d", False)),
                    "nodes": copy.deepcopy(pstate.nodes),
                    "signature": str(pstate.committed_signature),
                    "state": pstate.state,
                    "message": pstate.message,
                    "read_only": False,
                }
            ]
            for idx, anc in enumerate(pstate.locked_ancestors, start=1):
                entry = copy.deepcopy(anc)
                entry["level"] = idx
                entry["read_only"] = True
                chain.append(entry)
            return chain

    def ancestor_update_status(
        self, page_id: Optional[str] = None, *, from_level: int = 1
    ) -> Dict[str, Any]:
        """检查 ``level >= max(from_level, 1)`` 的存活祖先是否存在相对锁定版本的更新。"""
        pid = self._resolve_page_id(page_id)
        if pid != DEFAULT_PAGE_ID:
            self.register_page_lineage(pid)
        min_level = max(1, int(from_level or 1))
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            locked_list = copy.deepcopy(pstate.locked_ancestors)
        stale_levels: List[int] = []
        for idx, anc in enumerate(locked_list, start=1):
            if idx < min_level:
                continue
            anc_pid = str(anc.get("page_id") or "")
            if not anc_pid:
                continue
            # 确认祖先页仍然存活于工作区或管线状态表中
            with self._lock:
                live = self._pages.get(anc_pid)
                live_sig = live.committed_signature if live is not None else None
            if live_sig is None:
                continue
            # 若存在工作区，确认该祖先页未被删除
            ws = self._workspace_service()
            if ws is not None and self._get_page_record(anc_pid) is None:
                continue
            if str(live_sig) != str(anc.get("signature") or _EMPTY_SIGNATURE):
                stale_levels.append(idx)
        return {
            "page_id": pid,
            "ancestor_count": len(locked_list),
            "from_level": min_level,
            "has_updates": bool(stale_levels),
            "stale_levels": stale_levels,
        }

    def sync_ancestors(
        self, page_id: Optional[str] = None, *, from_level: int = 1
    ) -> Dict[str, Any]:
        """级联同步 ``level >= max(from_level, 1)`` 的全部存活祖先至各自最新已提交状态。

        只更新本页的 ``locked_ancestors`` 并重算本页，绝不反向修改祖先页自身状态。
        """
        self._guard()
        pid = self._resolve_page_id(page_id)
        if pid != DEFAULT_PAGE_ID:
            self.register_page_lineage(pid)
        min_level = max(1, int(from_level or 1))
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            locked_list = copy.deepcopy(pstate.locked_ancestors)
        if not locked_list:
            return {"ok": True, "code": "ok", "page_id": pid, "updated_levels": []}

        updated_levels: List[int] = []
        new_locked: List[Dict[str, Any]] = []
        ws = self._workspace_service()
        for idx, anc in enumerate(locked_list, start=1):
            if idx < min_level:
                new_locked.append(anc)
                continue
            anc_pid = str(anc.get("page_id") or "")
            # 已删除的祖先保留原锁定快照，继续向上更新更高级存活祖先
            if not anc_pid or (ws is not None and self._get_page_record(anc_pid) is None):
                new_locked.append(anc)
                continue
            with self._lock:
                has_live = anc_pid in self._pages
            if not has_live:
                new_locked.append(anc)
                continue
            fresh = self._build_ancestor_snapshot(anc_pid)
            if str(fresh.get("signature")) != str(anc.get("signature") or _EMPTY_SIGNATURE):
                updated_levels.append(idx)
            new_locked.append(fresh)

        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            pstate.locked_ancestors = new_locked
            stale_keys = [key for key in self._page_cache if key[0] == pid]
            for key in stale_keys:
                self._page_cache.pop(key, None)

        # 若本页是 3D 页且有已提交本页节点，或锁定了非空 3D 祖先，确保缓存就绪
        ctx = self.page_context(pid)
        if ctx.get("page_dim") == "3d":
            self._ensure_effective_3d_cached(pid)
        elif any(
            str(item.get("page_dim") or "") == "3d" and bool(item.get("nodes"))
            for item in new_locked
        ):
            self._ensure_effective_3d_cached(pid)

        self._emit(
            "ancestors_synced",
            {
                "page_id": pid,
                "from_level": min_level,
                "updated_levels": list(updated_levels),
            },
        )
        self._emit("state_changed", {"page_id": pid})
        return {
            "ok": True,
            "code": "ok",
            "page_id": pid,
            "from_level": min_level,
            "updated_levels": updated_levels,
        }

    # ------------------------------------------------------------------ 缺失步骤诊断
    def _inspect_nodes(
        self, nodes: Sequence[Mapping[str, Any]]
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """将当前节点分为「已启用可用」与「已启用缺失/不可用」。禁用节点不阻断计算。"""
        ready: List[Dict[str, Any]] = []
        missing_enabled: List[Dict[str, Any]] = []
        for idx, node in enumerate(nodes):
            if not bool(node.get("enabled", True)):
                continue
            mid = str(node.get("method_id") or "").strip()
            label = str(node.get("label") or mid)
            entry = self._catalog.get_method(mid) if mid else None
            if entry is None:
                entry = self._catalog.get_method(label)
            if entry is None:
                missing_enabled.append(
                    {
                        "index": idx,
                        "node_id": str(node.get("id") or ""),
                        "label": label,
                        "method_id": mid or label,
                        "provider_plugin_id": str(node.get("provider_plugin_id") or ""),
                        "method_version": str(node.get("method_version") or ""),
                        "reason": f"去噪算法 {label}（{mid or label}）未安装或未激活",
                    }
                )
                continue
            if not entry.available:
                missing_enabled.append(
                    {
                        "index": idx,
                        "node_id": str(node.get("id") or ""),
                        "label": entry.display_name,
                        "method_id": entry.method_id,
                        "provider_plugin_id": entry.owner_plugin_id,
                        "method_version": entry.version,
                        "reason": entry.unavailable_reason
                        or f"去噪算法 {entry.display_name} 当前不可用",
                    }
                )
                continue
            ready.append({"node": node, "entry": entry})
        return ready, missing_enabled

    def missing_enabled_nodes(self, page_id: Optional[str] = None) -> List[Dict[str, Any]]:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            nodes = copy.deepcopy(pstate.nodes)
        _, missing = self._inspect_nodes(nodes)
        return missing

    def has_unconfirmed_missing_steps(self, page_id: Optional[str] = None) -> bool:
        pid = self._resolve_page_id(page_id)
        missing = self.missing_enabled_nodes(pid)
        if not missing:
            return False
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            rec = pstate.execution_record
            if rec is None:
                return True
            skipped_ids = {str(s.get("node_id") or "") for s in rec.get("skipped_steps", ())}
            missing_ids = {str(m.get("node_id") or "") for m in missing}
            return not missing_ids.issubset(skipped_ids)

    def execution_record(self, page_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            return copy.deepcopy(pstate.execution_record)

    # ------------------------------------------------------------------ 状态快照
    def info(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        if self._closed:
            return {"state": "closed", "message": "", "signature": "", "cache_size": 0}
        pid = self._resolve_page_id(page_id)
        ctx = self.page_context(pid)
        anc_status = self.ancestor_update_status(pid, from_level=1)
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            nodes = copy.deepcopy(pstate.nodes)
            rec = copy.deepcopy(pstate.execution_record)
            info_dict = {
                "page_id": None if pid == DEFAULT_PAGE_ID else pid,
                "page_dim": ctx["page_dim"],
                "has_4d": ctx["has_4d"],
                "supported": ctx["supported"],
                "state": pstate.state,
                "message": pstate.message,
                "signature": pstate.signature,
                "committed_signature": pstate.committed_signature,
                "node_revision": pstate.node_revision,
                "active_node_count": len(pstate.active_methods),
                "node_count": len(pstate.nodes),
                "cache_size": len(self._cache) + len(self._page_cache),
                "task_id": pstate.task_id,
                "result_shape": None
                if pstate.result is None
                else tuple(int(v) for v in pstate.result.shape),
                "stale_discarded": self._stale_discarded,
                "execution_record": rec,
                "ancestor_count": anc_status["ancestor_count"],
                "has_ancestor_updates": anc_status["has_updates"],
                "stale_ancestor_levels": list(anc_status["stale_levels"]),
            }
        _, missing = self._inspect_nodes(nodes)
        info_dict["missing_nodes"] = missing
        info_dict["has_missing_enabled"] = bool(missing)
        return info_dict

    def status(self, page_id: Optional[str] = None) -> str:
        return str(self.info(page_id).get("state") or "")

    def current_nodes(self, page_id: Optional[str] = None) -> List[Dict[str, Any]]:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            return copy.deepcopy(self._ensure_page_state_locked(pid).nodes)

    def active_methods(self, page_id: Optional[str] = None) -> List[Dict[str, Any]]:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            return copy.deepcopy(self._ensure_page_state_locked(pid).active_methods)

    def signature(self, page_id: Optional[str] = None) -> str:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            return self._ensure_page_state_locked(pid).signature

    def committed_signature(self, page_id: Optional[str] = None) -> str:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            return self._ensure_page_state_locked(pid).committed_signature

    def page_committed_signature(self, page_id: str) -> str:
        """返回页面级缓存签名（含本页已提交签名与锁定祖先签名，用于画布缓存失效判定）。"""
        if self._closed or not page_id:
            return ""
        pid = str(page_id)
        with self._lock:
            pstate = self._pages.get(pid)
            if pstate is None:
                return ""
            anc_sigs = tuple(str(a.get("signature") or "") for a in pstate.locked_ancestors)
            return f"{pstate.committed_signature}|{anc_sigs!r}"

    def node_revision(self, page_id: Optional[str] = None) -> int:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            return self._ensure_page_state_locked(pid).node_revision

    def result_array(self, page_id: Optional[str] = None) -> Optional[np.ndarray]:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            return self._ensure_page_state_locked(pid).result

    def cached_for(
        self, source_id: str, data_generation: int, *, page_id: Optional[str] = None
    ) -> Optional[np.ndarray]:
        if self._closed:
            return None
        pid = self._resolve_page_id(page_id)
        with self._lock:
            sig = self._ensure_page_state_locked(pid).signature
            key = (str(source_id or ""), int(data_generation), sig)
            return self._cache.get(key)

    def committed_for(
        self, source_id: str, data_generation: int, *, page_id: Optional[str] = None
    ) -> Optional[np.ndarray]:
        if self._closed:
            return None
        pid = self._resolve_page_id(page_id)
        with self._lock:
            pstate = self._pages.get(pid)
            if pstate is None:
                return None
            sig = pstate.committed_signature
            if sig == _EMPTY_SIGNATURE:
                return None
            key = (str(source_id or ""), int(data_generation), sig)
            cached = self._cache.get(key)
            if cached is not None:
                return cached
            return pstate.result if (
                pstate.result is not None
                and str(pstate.target_source_id) == str(source_id or "")
                and int(pstate.target_generation) == int(data_generation)
            ) else None

    def targets_source(
        self, source_id: str, data_generation: int, *, page_id: Optional[str] = None
    ) -> bool:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            return (
                str(pstate.target_source_id or "") == str(source_id or "")
                and int(pstate.target_generation) == int(data_generation)
            )

    def cached_result(
        self, signature: Optional[str] = None, *, page_id: Optional[str] = None
    ) -> Optional[np.ndarray]:
        pid = self._resolve_page_id(page_id)
        with self._lock:
            target = (
                self._ensure_page_state_locked(pid).signature
                if signature is None
                else str(signature)
            )
            for (_sid, _gen, stored_signature), value in self._cache.items():
                if stored_signature == target:
                    return value
        return None

    def state_snapshot(self) -> Dict[str, Any]:
        """热重载/配方保存用纯 JSON 状态（v2：每页独立节点与锁定祖先链，保留顶层兼容字段）。"""
        with self._lock:
            active_pid = self._resolve_active_page_id_locked()
            active_state = self._ensure_page_state_locked(active_pid)
            pages_payload: Dict[str, Any] = {}
            for pid, pstate in self._pages.items():
                if pid == DEFAULT_PAGE_ID and len(self._pages) > 1 and not pstate.nodes:
                    continue
                entry: Dict[str, Any] = {
                    "nodes": copy.deepcopy(pstate.nodes),
                    "committed_nodes": copy.deepcopy(pstate.committed_nodes),
                    "committed_signature": str(pstate.committed_signature),
                    "locked_ancestors": copy.deepcopy(pstate.locked_ancestors),
                    "lineage_initialized": bool(pstate.lineage_initialized),
                }
                if pstate.execution_record is not None:
                    entry["execution_record"] = copy.deepcopy(pstate.execution_record)
                pages_payload[pid] = entry
            snapshot: Dict[str, Any] = {
                "schema_version": 2,
                "active_page_id": None if active_pid == DEFAULT_PAGE_ID else active_pid,
                "nodes": copy.deepcopy(active_state.nodes),
                "pages": pages_payload,
            }
            if active_state.execution_record is not None:
                snapshot["execution_record"] = copy.deepcopy(active_state.execution_record)
            return snapshot

    def restore_state(
        self,
        state: Mapping[str, Any],
        *,
        page_id_map: Optional[Mapping[str, str]] = None,
        root_page_id: Optional[str] = None,
    ) -> None:
        self._guard()
        if not isinstance(state, Mapping):
            return
        try:
            ver = int(state.get("schema_version", 1) or 1)
            if ver not in (1, 2):
                return
        except (TypeError, ValueError):
            return

        def _map_pid(raw_pid: Any) -> str:
            text = str(raw_pid or "")
            if page_id_map and text in page_id_map:
                return str(page_id_map[text])
            return text

        pages_raw = state.get("pages")
        if ver == 2 and isinstance(pages_raw, Mapping):
            restored_pages: Dict[str, _PageDenoiseState] = {}
            for raw_pid, raw_entry in pages_raw.items():
                if not isinstance(raw_entry, Mapping):
                    continue
                mapped_pid = _map_pid(raw_pid) or DEFAULT_PAGE_ID
                raw_nodes = raw_entry.get("nodes")
                if not isinstance(raw_nodes, list):
                    raw_nodes = []
                try:
                    normalized = _normalize_pipeline_nodes(
                        raw_nodes, self._catalog, preserve_unknown=True
                    )
                except ValueError:
                    normalized = []
                active = active_methods_from_nodes(normalized, catalog=self._catalog)
                sig = _canonical_signature(active)

                raw_committed = raw_entry.get("committed_nodes")
                if isinstance(raw_committed, list):
                    try:
                        committed_norm = _normalize_pipeline_nodes(
                            raw_committed, self._catalog, preserve_unknown=True
                        )
                    except ValueError:
                        committed_norm = []
                else:
                    committed_norm = copy.deepcopy(normalized)
                committed_active = active_methods_from_nodes(committed_norm, catalog=self._catalog)
                committed_sig = str(
                    raw_entry.get("committed_signature") or _canonical_signature(committed_active)
                )

                locked_raw = raw_entry.get("locked_ancestors")
                locked_list: List[Dict[str, Any]] = []
                if isinstance(locked_raw, list):
                    for anc in locked_raw:
                        if not isinstance(anc, Mapping):
                            continue
                        anc_copy = copy.deepcopy(dict(anc))
                        anc_copy["page_id"] = _map_pid(anc_copy.get("page_id"))
                        try:
                            anc_nodes = _normalize_pipeline_nodes(
                                anc_copy.get("nodes") or (),
                                self._catalog,
                                preserve_unknown=True,
                            )
                        except ValueError:
                            anc_nodes = []
                        anc_copy["nodes"] = anc_nodes
                        if not anc_copy.get("signature"):
                            anc_copy["signature"] = _canonical_signature(
                                active_methods_from_nodes(anc_nodes, catalog=self._catalog)
                            )
                        locked_list.append(anc_copy)

                pstate = _PageDenoiseState(
                    page_id=mapped_pid,
                    nodes=normalized,
                    active_methods=active,
                    node_revision=1,
                    signature=sig,
                    committed_signature=committed_sig,
                    committed_nodes=committed_norm,
                    committed_active_methods=committed_active,
                    state="idle",
                    message="",
                    locked_ancestors=locked_list,
                    lineage_initialized=bool(
                        raw_entry.get("lineage_initialized", bool(locked_list))
                    ),
                )
                saved_record = raw_entry.get("execution_record")
                if isinstance(saved_record, Mapping):
                    pstate.execution_record = copy.deepcopy(dict(saved_record))
                restored_pages[mapped_pid] = pstate

            with self._lock:
                if restored_pages:
                    self._pages.update(restored_pages)
                raw_active = state.get("active_page_id")
                if raw_active:
                    self._active_page_id = _map_pid(raw_active)
            self._emit("state_changed")
            return

        # Schema v1 / 传统全局去噪配方：恢复到指定根页或当前活动页
        nodes = state.get("nodes")
        if not isinstance(nodes, list):
            return
        try:
            normalized = _normalize_pipeline_nodes(nodes, self._catalog, preserve_unknown=True)
        except ValueError:
            return
        active = active_methods_from_nodes(normalized, catalog=self._catalog)
        signature = _canonical_signature(active)
        saved_record = state.get("execution_record")
        target_pid = (
            str(root_page_id)
            if root_page_id
            else self._resolve_page_id(None)
        )
        with self._lock:
            pstate = self._ensure_page_state_locked(target_pid)
            pstate.nodes = normalized
            pstate.active_methods = active
            pstate.node_revision += 1
            pstate.signature = signature
            pstate.state = "idle"
            pstate.message = ""
            if isinstance(saved_record, Mapping):
                pstate.execution_record = copy.deepcopy(dict(saved_record))
        self._emit("state_changed", {"page_id": None if target_pid == DEFAULT_PAGE_ID else target_pid})

    # ------------------------------------------------------------------ 管线编辑
    def set_pipeline(self, nodes: Any, *, page_id: Optional[str] = None) -> Dict[str, Any]:
        self._guard()
        pid = self._resolve_page_id(page_id)
        normalized = _normalize_pipeline_nodes(nodes or (), self._catalog, preserve_unknown=False)
        active = active_methods_from_nodes(normalized, catalog=self._catalog)
        signature = _canonical_signature(active)
        old_handle = None
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            pstate.nodes = normalized
            pstate.active_methods = active
            pstate.node_revision += 1
            revision = pstate.node_revision
            pstate.signature = signature
            pstate.state = "pending"
            pstate.message = ""
            request = pstate.active_request
            if request is not None and request.get("signature") != signature:
                old_handle = pstate.active_handle
                pstate.active_handle = None
                pstate.active_request = None
        if old_handle is not None:
            try:
                old_handle.cancel()
            except Exception:
                pass
        self._emit("pipeline_edited", {"page_id": None if pid == DEFAULT_PAGE_ID else pid})
        return {
            "ok": True,
            "code": "ok",
            "page_id": None if pid == DEFAULT_PAGE_ID else pid,
            "status": "pending",
            "signature": signature,
            "node_revision": revision,
            "node_count": len(normalized),
        }

    def _mark_error(
        self,
        pid: str,
        message: str,
        *,
        code: str = "invalid_params",
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            pstate.state = "error"
            pstate.message = str(message)
            signature = pstate.signature
        self._emit("state_changed", {"page_id": None if pid == DEFAULT_PAGE_ID else pid})
        out: Dict[str, Any] = {
            "ok": False,
            "code": str(code),
            "page_id": None if pid == DEFAULT_PAGE_ID else pid,
            "status": "error",
            "message": str(message),
            "signature": signature,
        }
        if extra:
            out.update(dict(extra))
        return out

    # ------------------------------------------------------------------ 3D/4D 组合节点与按需计算
    def _effective_3d_nodes_for_page_locked(self, pid: str) -> List[Dict[str, Any]]:
        """返回指定页面在读取 3D/4D 源体时应当应用的有效去噪节点链（从根到当前）。"""
        pstate = self._pages.get(pid)
        if pstate is None:
            return []
        chain_nodes: List[Dict[str, Any]] = []
        # 派生体的去噪由结果页在求导后执行，不能同时提前作用到原始强度。
        for anc in reversed(pstate.locked_ancestors):
            if anc.get("page_dim") != "3d" or not anc.get("nodes"):
                continue
            kind = anc.get("page_kind")
            if not kind:  # 兼容未保存页型的锁定链
                parent = self._get_page_record(str(anc.get("page_id") or ""))
                kind = getattr(parent, "page_kind", "")
            if kind not in _PAGE_KINDS_SECOND_DERIVATIVE:
                chain_nodes.extend(copy.deepcopy(anc["nodes"]))
        # 仅源体页的已提交节点参与源级变换。
        page = self._get_page_record(pid)
        dim = classify_page_denoise_dim(page) if page is not None else "3d"
        if dim == "3d" and getattr(page, "page_kind", "") not in _PAGE_KINDS_SECOND_DERIVATIVE:
            chain_nodes.extend(copy.deepcopy(pstate.committed_nodes))
        return chain_nodes

    def _resolve_steps_for_nodes(
        self,
        nodes: Sequence[Mapping[str, Any]],
        *,
        data_shape: Optional[Tuple[int, ...]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Any], List[str], List[Dict[str, Any]]]:
        ready_items, missing_enabled = self._inspect_nodes(nodes)
        executed_meta: List[Dict[str, Any]] = []
        resolved_steps: List[Dict[str, Any]] = []
        handles_to_check: List[Any] = []
        involved_plugins: List[str] = []
        for item in ready_items:
            entry: DenoiseMethodEntry = item["entry"]
            node = item["node"]
            val = self._catalog.validate_params(
                entry,
                node.get("params") or {},
                data_shape=data_shape,
                source_version=str(node.get("param_version") or "") or None,
            )
            if not val.ok:
                raise ValueError(f"{entry.display_name}：{val.error_message}")
            meta = {
                "id": str(node.get("id") or ""),
                "label": entry.legacy_name if entry.is_builtin else entry.display_name,
                "method_id": entry.method_id,
                "provider_plugin_id": entry.owner_plugin_id,
                "method_version": entry.version,
                "param_version": entry.param_version,
                "params": copy.deepcopy(val.params),
            }
            executed_meta.append(meta)
            handle = None
            if not entry.is_builtin:
                handle = self._catalog.resolve_handle(entry)
                if handle is not None:
                    handles_to_check.append(handle)
                if entry.owner_plugin_id and entry.owner_plugin_id not in involved_plugins:
                    involved_plugins.append(entry.owner_plugin_id)
            resolved_steps.append(
                {
                    "node_id": str(node.get("id") or ""),
                    "entry": entry,
                    "handle": handle,
                    "params": copy.deepcopy(val.params),
                }
            )
        return resolved_steps, executed_meta, handles_to_check, involved_plugins, missing_enabled

    def _has_any_3d_transform_locked(self) -> bool:
        for pstate in self._pages.values():
            if pstate.committed_signature != _EMPTY_SIGNATURE:
                return True
            for anc in pstate.locked_ancestors:
                if str(anc.get("page_dim") or "") == "3d" and str(
                    anc.get("signature") or _EMPTY_SIGNATURE
                ) != _EMPTY_SIGNATURE:
                    return True
        return False

    def has_any_3d_transform(self) -> bool:
        if self._closed:
            return False
        with self._lock:
            return self._has_any_3d_transform_locked()

    def _effective_3d_for_snapshot(
        self, snapshot: DataSnapshot
    ) -> Tuple[Optional[np.ndarray], Optional[Dict[str, Any]]]:
        """按 ``snapshot.page_id`` 解析该页对应的 3D/4D 去噪结果（优先命中缓存，缺失按需计算）。"""
        if self._closed:
            return None, None
        raw_pid = getattr(snapshot, "page_id", None)
        pid = str(raw_pid).strip() if raw_pid else self._resolve_page_id(None)
        if pid != DEFAULT_PAGE_ID:
            self.register_page_lineage(pid)
        with self._lock:
            eff_nodes = self._effective_3d_nodes_for_page_locked(pid)
            pstate = self._pages.get(pid)
        if not eff_nodes:
            return None, None

        source_array = as_readonly(np.asarray(snapshot.array))
        source_id = str(getattr(snapshot, "source_id", "") or "")
        generation = int(getattr(snapshot, "data_generation", 0) or 0)
        try:
            resolved_steps, executed_meta, _handles, _plugins, _missing = (
                self._resolve_steps_for_nodes(eff_nodes, data_shape=source_array.shape)
            )
        except Exception:
            return None, None
        if not resolved_steps:
            return None, None

        sig = _canonical_signature(executed_meta)
        key = (source_id, generation, sig)
        with self._lock:
            cached = self._cache.get(key)
            cached_rec = self._cache_records.get(key)
        if cached is not None:
            return cached, copy.deepcopy(cached_rec) if cached_rec is not None else (
                copy.deepcopy(pstate.execution_record) if pstate is not None else None
            )

        # 按需计算（例如配方恢复后首次渲染，或子页锁定链组合尚未缓存）
        try:
            computed = _denoise_task(
                {
                    "data": source_array,
                    "steps": resolved_steps,
                    "catalog": self._catalog,
                    "axes": tuple(getattr(snapshot, "axes", ()) or ()),
                    "scan": getattr(snapshot, "scan", None),
                    "source_id": source_id,
                    "data_generation": generation,
                    "methods": executed_meta,
                },
                {"signature": sig},
            )
            arr = np.ascontiguousarray(computed, dtype=np.float32)
            arr.setflags(write=False)
            rec = {
                "complete": True,
                "executed_steps": copy.deepcopy(executed_meta),
                "skipped_steps": [],
                "source_id": source_id,
                "data_generation": generation,
                "signature": sig,
                "recorded_at": time.time(),
            }
            with self._lock:
                self._cache[key] = arr
                self._cache_records[key] = rec
            return arr, copy.deepcopy(rec)
        except Exception:
            return None, None

    def _ensure_effective_3d_cached(self, pid: str) -> None:
        data = self._data_service()
        if data is None:
            return
        try:
            snap = data.capture_view_data(
                page_id=None if pid == DEFAULT_PAGE_ID else pid,
                scope="source_raw",
                include_source_transforms=False,
            )
        except Exception:
            return
        if isinstance(snap, DataSnapshot):
            self._effective_3d_for_snapshot(snap)

    # ------------------------------------------------------------------ 2D / 1D 页面级变换
    def _run_nodes_on_array(
        self,
        pid: str,
        array: np.ndarray,
        nodes: Sequence[Mapping[str, Any]],
        *,
        axes: Tuple[Any, ...] = (),
        scan: Any = None,
        source_id: str = "",
        data_generation: int = 0,
    ) -> Tuple[Optional[np.ndarray], Optional[Dict[str, Any]]]:
        arr = as_readonly(np.asarray(array))
        try:
            resolved_steps, executed_meta, _handles, _plugins, skipped = (
                self._resolve_steps_for_nodes(nodes, data_shape=arr.shape)
            )
        except Exception:
            return None, None
        if not resolved_steps:
            return None, None
        sig = _canonical_signature(executed_meta)
        fp = _array_fingerprint(arr)
        cache_key = (pid, fp, sig)
        with self._lock:
            cached = self._page_cache.get(cache_key)
        if cached is not None:
            rec = {
                "complete": not bool(skipped),
                "executed_steps": copy.deepcopy(executed_meta),
                "skipped_steps": copy.deepcopy(skipped),
                "source_id": source_id,
                "data_generation": int(data_generation),
                "signature": sig,
            }
            return cached, rec
        result = _denoise_task(
            {
                "data": arr,
                "steps": resolved_steps,
                "catalog": self._catalog,
                "axes": axes,
                "scan": scan,
                "source_id": source_id,
                "data_generation": int(data_generation),
                "methods": executed_meta,
            },
            {"signature": sig},
        )
        out = np.ascontiguousarray(result, dtype=np.float32)
        out.setflags(write=False)
        with self._lock:
            if len(self._page_cache) > 64:
                self._page_cache.clear()
            self._page_cache[cache_key] = out
        rec = {
            "complete": not bool(skipped),
            "executed_steps": copy.deepcopy(executed_meta),
            "skipped_steps": copy.deepcopy(skipped),
            "source_id": source_id,
            "data_generation": int(data_generation),
            "signature": sig,
        }
        return out, rec

    def apply_page_transform(
        self,
        page_id: Optional[str],
        model: Any,
        *,
        override_nodes: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Any:
        """对页面渲染模型（2D ``MAP_2D``、1D ``CURVE_1D``、多曲线字典或 3D 派生体）应用本页去噪。"""
        if self._closed or model is None:
            return model
        pid = self._resolve_page_id(page_id)
        if override_nodes is not None:
            nodes = list(override_nodes)
        else:
            with self._lock:
                pstate = self._pages.get(pid)
                if pstate is None or not pstate.committed_nodes:
                    return model
                nodes = copy.deepcopy(pstate.committed_nodes)
        if not nodes:
            return model

        # 1) DataSnapshot（2D 图 / 1D 单曲线 / 3D 派生体如 3D 二阶导）
        if isinstance(model, DataSnapshot):
            meta = dict(model.metadata) if isinstance(model.metadata, Mapping) else {}
            if meta.get("page_denoise_applied_id") == pid:
                return model
            arr = np.asarray(model.array)
            if model.kind is DataKind.VOLUME_3D and arr.ndim == 3:
                # 若源级变换已应用本页 3D 去噪（如 builtin:home），绝不二次去噪
                applied_src = tuple(meta.get("applied_source_transforms") or ())
                if "builtin.denoise:source" in applied_src:
                    return model
            if arr.ndim not in (1, 2, 3):
                return model
            denoised, rec = self._run_nodes_on_array(
                pid,
                arr,
                nodes,
                axes=tuple(getattr(model, "axes", ()) or ()),
                scan=getattr(model, "scan", None),
                source_id=str(getattr(model, "source_id", "") or ""),
                data_generation=int(getattr(model, "data_generation", 0) or 0),
            )
            if denoised is None:
                return model
            meta["page_denoise_applied_id"] = pid
            if rec is not None:
                meta["denoise_execution"] = rec
                meta["denoise"] = rec.get("signature")
            return replace(model, array=denoised, metadata=meta)

        # 2) 能谱分析上下文 dict（单曲线 view='1d' 或多曲线含 curves=[...]）
        if isinstance(model, Mapping):
            if model.get("page_denoise_applied_id") == pid:
                return model
            curves = model.get("curves")
            if isinstance(curves, (list, tuple)) and curves:
                updated_curves = []
                any_changed = False
                last_rec = None
                for curve in curves:
                    if not isinstance(curve, Mapping) or curve.get("y_data") is None:
                        updated_curves.append(curve)
                        continue
                    y_arr = np.asarray(curve.get("y_data"), dtype=np.float32).reshape(-1)
                    denoised, rec = self._run_nodes_on_array(pid, y_arr, nodes)
                    if denoised is not None:
                        c_copy = copy.deepcopy(dict(curve))
                        c_copy["y_data"] = denoised
                        updated_curves.append(c_copy)
                        any_changed = True
                        last_rec = rec
                    else:
                        updated_curves.append(curve)
                if not any_changed:
                    return model
                out_ctx = copy.deepcopy(dict(model))
                out_ctx["curves"] = updated_curves
                out_ctx["page_denoise_applied_id"] = pid
                if last_rec is not None:
                    out_ctx["denoise_execution"] = last_rec
                return out_ctx
            if model.get("view") == "1d" and model.get("y_data") is not None:
                y_arr = np.asarray(model.get("y_data"), dtype=np.float32).reshape(-1)
                denoised, rec = self._run_nodes_on_array(pid, y_arr, nodes)
                if denoised is None:
                    return model
                out_ctx = copy.deepcopy(dict(model))
                out_ctx["y_data"] = denoised
                out_ctx["page_denoise_applied_id"] = pid
                if rec is not None:
                    out_ctx["denoise_execution"] = rec
                return out_ctx
        return model

    # ------------------------------------------------------------------ 异步应用
    def _apply_2d_or_1d_page(
        self,
        pid: str,
        page_dim: str,
        ready_items: List[Dict[str, Any]],
        executed_meta: List[Dict[str, Any]],
        skipped_meta: List[Dict[str, Any]],
        effective_signature: str,
        revision: int,
    ) -> Dict[str, Any]:
        """2D / 1D 页面的去噪提交：校验参数并提交生效，渲染时通过 ``apply_page_transform`` 落地。"""
        # 1) 静态参数与维度校验（确保所有步骤适用于当前页面维度）
        expected_ndim = 2 if page_dim == "2d" else 1
        for idx, item in enumerate(ready_items):
            entry: DenoiseMethodEntry = item["entry"]
            node = item["node"]
            if not entry.supports_ndim(expected_ndim):
                return self._mark_error(
                    pid,
                    f"{entry.display_name} 不适用于 {page_dim.upper()} 视图。",
                )
            val = self._catalog.validate_params(
                entry,
                node.get("params") or {},
                data_shape=None,
                source_version=str(node.get("param_version") or "") or None,
            )
            if not val.ok:
                return self._mark_error(pid, f"{entry.display_name}：{val.error_message}")
            executed_meta[idx]["params"] = copy.deepcopy(val.params)

        effective_signature = _canonical_signature(executed_meta, skipped_meta)
        record = {
            "complete": not bool(skipped_meta),
            "executed_steps": copy.deepcopy(executed_meta),
            "skipped_steps": copy.deepcopy(skipped_meta),
            "source_id": str(self.page_context(pid).get("source_id") or ""),
            "data_generation": 0,
            "signature": effective_signature,
            "recorded_at": time.time(),
        }
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            if pstate.node_revision != revision:
                return {
                    "ok": False,
                    "code": "stale_instance",
                    "status": pstate.state,
                    "signature": pstate.signature,
                }
            pstate.committed_nodes = copy.deepcopy(pstate.nodes)
            pstate.committed_active_methods = copy.deepcopy(pstate.active_methods)
            pstate.committed_signature = effective_signature
            pstate.execution_record = copy.deepcopy(record)
            pstate.state = "applied"
            pstate.message = ""
            pstate.task_id = ""
            stale_keys = [key for key in self._page_cache if key[0] == pid]
            for key in stale_keys:
                self._page_cache.pop(key, None)

        event_pid = None if pid == DEFAULT_PAGE_ID else pid
        self._emit("state_changed", {"page_id": event_pid})
        self._emit("pipeline_applied", {"page_id": event_pid})
        return {
            "ok": True,
            "code": "ok",
            "page_id": event_pid,
            "status": "applied",
            "signature": effective_signature,
            "task_id": "",
            "execution_record": copy.deepcopy(record),
        }

    def apply_async(
        self,
        *,
        allow_skip_missing: bool = False,
        page_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """验证指定页面（默认聚焦页）管线并提交计算；存在缺失算法须经确认跳过。"""
        self._guard()
        pid = self._resolve_page_id(page_id)
        if pid != DEFAULT_PAGE_ID:
            self.register_page_lineage(pid)
        ctx = self.page_context(pid)
        page_dim = str(ctx.get("page_dim") or "3d")
        if page_dim == "unsupported":
            return self._mark_error(pid, "当前视图类型不支持去噪流水线。", code="invalid_params")

        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            nodes_copy = copy.deepcopy(pstate.nodes)
            revision = pstate.node_revision

        ready_items, missing_enabled = self._inspect_nodes(nodes_copy)
        if missing_enabled and not allow_skip_missing:
            names = "、".join(item["label"] for item in missing_enabled)
            return self._mark_error(
                pid,
                f"去噪管线包含缺失或不可用的已启用步骤：{names}。请先安装对应插件，或显式确认跳过后再计算。",
                code=ErrorCode.MISSING_STEP_CONFIRMATION.value,
                extra={"missing_nodes": missing_enabled, "requires_skip_confirmation": True},
            )

        executed_meta = [
            {
                "id": str(item["node"].get("id") or ""),
                "label": item["entry"].legacy_name
                if item["entry"].is_builtin
                else item["entry"].display_name,
                "method_id": item["entry"].method_id,
                "provider_plugin_id": item["entry"].owner_plugin_id,
                "method_version": item["entry"].version,
                "param_version": item["entry"].param_version,
                "params": copy.deepcopy(dict(item["node"].get("params") or {})),
            }
            for item in ready_items
        ]
        skipped_meta = [
            {
                "node_id": item["node_id"],
                "label": item["label"],
                "method_id": item["method_id"],
                "provider_plugin_id": item["provider_plugin_id"],
                "reason": item["reason"],
            }
            for item in missing_enabled
        ]
        effective_signature = _canonical_signature(executed_meta, skipped_meta)
        event_pid = None if pid == DEFAULT_PAGE_ID else pid

        if not ready_items:
            old_handle = None
            with self._lock:
                pstate = self._ensure_page_state_locked(pid)
                record = {
                    "complete": not bool(skipped_meta),
                    "executed_steps": [],
                    "skipped_steps": skipped_meta,
                    "source_id": pstate.target_source_id,
                    "data_generation": pstate.target_generation,
                    "signature": effective_signature,
                    "recorded_at": time.time(),
                }
                old_handle = pstate.active_handle
                pstate.active_handle = None
                pstate.active_request = None
                pstate.result = None
                pstate.committed_nodes = []
                pstate.committed_active_methods = []
                pstate.committed_signature = effective_signature
                pstate.execution_record = record
                pstate.state = "applied"
                pstate.message = ""
                stale_keys = [key for key in self._page_cache if key[0] == pid]
                for key in stale_keys:
                    self._page_cache.pop(key, None)
                if not self._has_any_3d_transform_locked():
                    self._cache.clear()
                    self._cache_records.clear()
            if old_handle is not None:
                try:
                    old_handle.cancel()
                except Exception:
                    pass
            self._emit("state_changed", {"page_id": event_pid})
            self._emit("pipeline_applied", {"page_id": event_pid})
            return {
                "ok": True,
                "code": "ok",
                "page_id": event_pid,
                "status": "applied",
                "signature": effective_signature,
                "task_id": "",
                "execution_record": copy.deepcopy(record),
            }

        # 2D / 1D 页面走页面级后处理管线
        if page_dim in ("1d", "2d"):
            return self._apply_2d_or_1d_page(
                pid,
                page_dim,
                ready_items,
                executed_meta,
                skipped_meta,
                effective_signature,
                revision,
            )

        # 3D / 4D 页面走后台计算 + 内容寻址缓存
        data = self._data_service()
        compute = self._compute_service()
        if data is None or compute is None:
            return self._mark_error(
                pid,
                "数据服务或计算服务不可用，无法执行去噪。",
                code="input_unavailable",
            )
        try:
            snapshot = data.capture_view_data(
                page_id=None if pid == DEFAULT_PAGE_ID else pid,
                scope="source_raw",
                include_source_transforms=False,
            )
        except Exception as exc:
            code = exc.code.value if isinstance(exc, BandScopeError) else "input_unavailable"
            return self._mark_error(pid, str(exc) or "无法获取源数据。", code=code)

        source_array = as_readonly(np.asarray(getattr(snapshot, "array", snapshot)))
        shape = tuple(int(v) for v in source_array.shape)
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        scan = getattr(snapshot, "scan", None)

        # 若本页锁定了 3D 祖先节点，串联在前面一起计算最终缓存体
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            ancestor_3d_nodes: List[Dict[str, Any]] = []
            for anc in reversed(pstate.locked_ancestors):
                if str(anc.get("page_dim") or "") == "3d":
                    ancestor_3d_nodes.extend(copy.deepcopy(anc.get("nodes") or ()))

        combined_nodes = ancestor_3d_nodes + copy.deepcopy(nodes_copy)
        try:
            resolved_steps, combined_meta, handles_to_check, involved_plugins, _ = (
                self._resolve_steps_for_nodes(combined_nodes, data_shape=shape)
            )
        except Exception as exc:
            err_code = "plugin_provider_missing" if isinstance(exc, StalePluginInstanceError) else "invalid_params"
            return self._mark_error(pid, str(exc), code=err_code)

        # 同步规范化后的本页 executed_meta
        anc_count = len(combined_meta) - len(executed_meta)
        if anc_count >= 0:
            executed_meta = combined_meta[anc_count:]

        effective_signature = _canonical_signature(executed_meta, skipped_meta)
        combined_signature = _canonical_signature(combined_meta, skipped_meta)
        generation = int(getattr(snapshot, "data_generation", 0) or 0)
        source_id = str(getattr(snapshot, "source_id", "") or "")
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            pstate.target_source_id = source_id
            pstate.target_generation = int(generation)
        cache_key = (source_id, generation, combined_signature)
        cached = None
        cached_record = None
        old_handle = None
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            cached = self._cache.get(cache_key)
            cached_record = self._cache_records.get(cache_key)
            if cached is not None:
                old_handle = pstate.active_handle
                pstate.active_handle = None
                pstate.active_request = None
                pstate.result = cached
                pstate.committed_nodes = copy.deepcopy(pstate.nodes)
                pstate.committed_active_methods = copy.deepcopy(pstate.active_methods)
                pstate.committed_signature = effective_signature
                pstate.execution_record = (
                    copy.deepcopy(cached_record)
                    if cached_record is not None
                    else {
                        "complete": not bool(skipped_meta),
                        "executed_steps": executed_meta,
                        "skipped_steps": skipped_meta,
                        "source_id": source_id,
                        "data_generation": generation,
                        "signature": effective_signature,
                        "recorded_at": time.time(),
                    }
                )
                pstate.state = "applied"
                pstate.message = ""
                pstate.task_id = ""
            else:
                self._request_seq += 1
                token = self._request_seq
                request = {
                    "token": token,
                    "page_id": pid,
                    "signature": effective_signature,
                    "combined_signature": combined_signature,
                    "source_id": source_id,
                    "generation": generation,
                    "node_revision": revision,
                    "nodes_snapshot": copy.deepcopy(pstate.nodes),
                    "active_methods_snapshot": copy.deepcopy(pstate.active_methods),
                    "handles": tuple(handles_to_check),
                    "executed_steps": copy.deepcopy(executed_meta),
                    "skipped_steps": copy.deepcopy(skipped_meta),
                }
                old_handle = pstate.active_handle
                pstate.active_handle = None
                pstate.active_request = request
                pstate.state = "running"
                pstate.message = ""
                pstate.task_id = ""
        if old_handle is not None:
            try:
                old_handle.cancel()
            except Exception:
                pass
        if cached is not None:
            self._emit("state_changed", {"page_id": event_pid})
            self._emit("pipeline_applied", {"page_id": event_pid})
            return {
                "ok": True,
                "code": "ok",
                "page_id": event_pid,
                "status": "applied",
                "signature": effective_signature,
                "task_id": "",
                "cached": True,
                "execution_record": self.execution_record(pid),
            }
        self._emit("state_changed", {"page_id": event_pid})

        def on_finished(handle: Any) -> None:
            self._on_task_finished(request, handle)

        task_params: Dict[str, Any] = {"signature": combined_signature}
        if event_pid is not None:
            task_params["page_id"] = event_pid
        if involved_plugins:
            task_params["__involved_plugins__"] = list(involved_plugins)
        try:
            handle = compute.submit_task(
                _denoise_task,
                inputs={
                    "data": source_array,
                    "steps": resolved_steps,
                    "catalog": self._catalog,
                    "axes": axes,
                    "scan": scan,
                    "source_id": source_id,
                    "data_generation": generation,
                    "methods": copy.deepcopy(combined_meta),
                },
                params=task_params,
                title="去噪流水线",
                owner_plugin_id=self._plugin_id,
                data_generation=generation,
                timeout=120.0,
                heavy=True,
                on_finished=on_finished,
            )
        except Exception as exc:
            with self._lock:
                pstate = self._ensure_page_state_locked(pid)
                if pstate.active_request is request:
                    pstate.active_request = None
                    pstate.state = "error"
                    pstate.message = str(exc) or "提交去噪任务失败。"
            self._emit("state_changed", {"page_id": event_pid})
            return {
                "ok": False,
                "code": getattr(getattr(exc, "code", None), "value", "task_busy"),
                "page_id": event_pid,
                "status": "error",
                "message": str(exc) or "提交去噪任务失败。",
                "signature": effective_signature,
            }
        task_id = str(getattr(handle, "task_id", "") or "")
        with self._lock:
            pstate = self._ensure_page_state_locked(pid)
            if pstate.active_request is request:
                pstate.active_handle = handle
                pstate.task_id = task_id
            snapshot_info = {
                "state": pstate.state,
                "message": pstate.message,
                "signature": effective_signature,
                "task_id": pstate.task_id,
            }
            already_finished = pstate.active_request is not request
        if not already_finished:
            self._emit("state_changed", {"page_id": event_pid})
        return {
            "ok": snapshot_info["state"] != "error" if already_finished else True,
            "code": "ok" if snapshot_info["state"] != "error" else "invalid_params",
            "page_id": event_pid,
            "status": snapshot_info["state"],
            "message": snapshot_info["message"],
            "signature": effective_signature,
            "task_id": task_id,
            "execution_record": self.execution_record(pid) if already_finished else None,
        }

    # ------------------------------------------------------------------ 任务完成
    def _on_task_finished(self, request: Dict[str, Any], handle: Any) -> None:
        pid = str(request.get("page_id") or DEFAULT_PAGE_ID)
        event_pid = None if pid == DEFAULT_PAGE_ID else pid
        with self._lock:
            pstate = self._pages.get(pid)
            if self._closed or pstate is None or pstate.active_request is not request:
                if not self._closed:
                    self._stale_discarded += 1
                return
            if int(request.get("node_revision", -1)) != pstate.node_revision:
                pstate.active_request = None
                pstate.active_handle = None
                self._stale_discarded += 1
                return
            pstate.active_request = None
            pstate.active_handle = None

        for ext_handle in request.get("handles") or ():
            valid_fn = getattr(ext_handle, "is_valid", None)
            if callable(valid_fn) and not valid_fn():
                with self._lock:
                    self._stale_discarded += 1
                self._finish_failure(pid, "去噪算法提供者已重载或停用，旧任务结果已作废。")
                return

        state = ""
        try:
            state = _state_text(handle.state())
        except Exception:
            state = ""
        if state == TaskState.SUCCEEDED.value or (not state and self._call_succeeded(handle)):
            try:
                value = handle.result(timeout=0.0)
            except Exception as exc:
                self._finish_failure(pid, str(exc) or "去噪结果不可用。")
                return
            try:
                array = np.ascontiguousarray(value, dtype=np.float32)
            except Exception as exc:
                self._finish_failure(pid, f"去噪结果无法转换为数值数组：{exc}")
                return
            array.setflags(write=False)
            combined_sig = str(request.get("combined_signature") or request["signature"])
            key = (request["source_id"], int(request["generation"]), combined_sig)
            record = {
                "complete": not bool(request.get("skipped_steps")),
                "executed_steps": copy.deepcopy(request.get("executed_steps") or []),
                "skipped_steps": copy.deepcopy(request.get("skipped_steps") or []),
                "source_id": request["source_id"],
                "data_generation": int(request["generation"]),
                "signature": request["signature"],
                "recorded_at": time.time(),
            }
            with self._lock:
                pstate = self._pages.get(pid)
                if self._closed or pstate is None:
                    return
                self._cache[key] = array
                self._cache_records[key] = record
                pstate.result = array
                pstate.committed_nodes = copy.deepcopy(request.get("nodes_snapshot") or pstate.nodes)
                pstate.committed_active_methods = copy.deepcopy(
                    request.get("active_methods_snapshot") or pstate.active_methods
                )
                pstate.committed_signature = request["signature"]
                pstate.execution_record = copy.deepcopy(record)
                pstate.state = "applied"
                pstate.message = ""
            self._emit("state_changed", {"page_id": event_pid})
            self._emit("pipeline_applied", {"page_id": event_pid})
            return

        message = ""
        try:
            handle.result(timeout=0.0)
        except Exception as exc:
            message = str(exc)
        if not message:
            if state == TaskState.CANCELLED.value:
                message = "去噪计算已取消。"
            elif state == TaskState.TIMEOUT.value:
                message = "去噪计算超时。"
            else:
                message = "去噪计算失败。"
        self._finish_failure(pid, message)

    @staticmethod
    def _call_succeeded(handle: Any) -> bool:
        try:
            handle.result(timeout=0.0)
            return True
        except Exception:
            return False

    def _finish_failure(self, pid: str, message: str) -> None:
        event_pid = None if pid == DEFAULT_PAGE_ID else pid
        with self._lock:
            pstate = self._pages.get(pid)
            if self._closed or pstate is None:
                return
            pstate.state = "error"
            pstate.message = str(message)
        self._emit("state_changed", {"page_id": event_pid})

    # ------------------------------------------------------------------ 广播
    def _emit(self, event: str, extra: Optional[Mapping[str, Any]] = None) -> None:
        if self._closed:
            return
        extra_dict = dict(extra) if isinstance(extra, Mapping) else {}
        target_pid = extra_dict.get("page_id")
        info = self.info(target_pid)
        payload: Dict[str, Any] = {"event": str(event)}
        payload.update(info)
        if extra_dict:
            payload.update(extra_dict)
        with self._lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(dict(payload))
            except Exception:  # noqa: BLE001
                pass
        publisher = getattr(self._ctx, "publish", None)
        if callable(publisher):
            try:
                publisher(f"{self._plugin_id}.{event}", dict(payload))
            except Exception:
                pass


class DenoiseSourceTransform:
    """``ext.source_transforms`` 贡献项：按页面及其锁定祖先链把 3D/4D 去噪结果接入源级抓取。"""

    transform_id = "builtin.denoise:source"

    def __init__(self, pipeline: "SourceDenoisePipeline") -> None:
        self._pipeline = pipeline

    def matches(self, source_id: str, data_generation: int) -> bool:
        pipeline = self._pipeline
        if pipeline is None:
            return False
        try:
            if not pipeline.health_check():
                return False
            return pipeline.has_any_3d_transform()
        except Exception:
            return False

    def transform(self, snapshot: DataSnapshot) -> DataSnapshot:
        pipeline = self._pipeline
        if pipeline is None or not isinstance(snapshot, DataSnapshot):
            return snapshot
        try:
            if not pipeline.health_check():
                return snapshot
            meta = dict(snapshot.metadata) if isinstance(snapshot.metadata, Mapping) else {}
            applied_ids = meta.get("applied_source_transforms") or ()
            if self.transform_id in applied_ids:
                return snapshot
            cached, exec_rec = pipeline._effective_3d_for_snapshot(snapshot)
            if cached is None:
                return snapshot
            source_array = np.asarray(snapshot.array)
            result_array = np.asarray(cached)
            if result_array.ndim == source_array.ndim:
                if tuple(result_array.shape) != tuple(source_array.shape):
                    return snapshot
                new_array = result_array
            elif result_array.ndim == 4 and source_array.ndim == 3:
                aggregation = str(meta.get("aggregation") or "")
                value = None
                if aggregation == "time_interval_sum":
                    time_range = meta.get("time_range")
                    if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
                        low, high = sorted((int(time_range[0]), int(time_range[1])))
                        low = max(0, min(result_array.shape[3] - 1, low))
                        high = max(0, min(result_array.shape[3] - 1, high))
                        value = np.sum(
                            result_array[..., low : high + 1], axis=3, dtype=np.float32
                        )
                if value is None:
                    raw_index = meta.get("frame_index", snapshot.frame_index)
                    if raw_index is None:
                        raw_index = 0
                    index = max(0, min(result_array.shape[3] - 1, int(raw_index)))
                    value = np.asarray(result_array[..., index])
                if tuple(np.asarray(value).shape) != tuple(source_array.shape):
                    return snapshot
                new_array = value
            else:
                return snapshot
            if new_array is source_array:
                return snapshot
            if exec_rec is not None:
                meta["denoise_execution"] = exec_rec
                meta["denoise"] = exec_rec.get("signature")
            return replace(
                snapshot,
                array=np.ascontiguousarray(new_array, dtype=np.float32),
                metadata=meta,
            )
        except Exception:
            return snapshot


__all__ = [
    "DEFAULT_PAGE_ID",
    "PIPELINE_SERVICE_ID",
    "SourceDenoisePipeline",
    "DenoiseSourceTransform",
    "_denoise_task",
    "active_methods_from_nodes",
    "classify_page_denoise_dim",
]
