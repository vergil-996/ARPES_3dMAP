# -*- coding: utf-8 -*-
"""``builtin.denoise`` 的共享源级去噪管线（纯模型，零 Qt/VTK 导入）。

职责：
- 通过 ``DenoiseMethodCatalog``（``ext.denoise_methods``）统一发现、校验并执行内置六种与外部算法；
- 维护源级共享管线节点、修订号、缺失节点保留与「确认后跳过」规则；
- 以 ``(source_id, data_generation, signature)`` 为键缓存只读去噪数组（签名含提供者、算法与参数版本）；
- 提交结果前复核节点修订、数据代次与受控句柄有效性，旧任务/异常/错误输出绝不覆盖最近成功结果；
- 记录完整 ``execution_record``（实际执行步骤与跳过步骤差异），供查看、重算、配方与导出共享。
"""
from __future__ import annotations

import copy
import json
import threading
import time
import uuid
import weakref
from dataclasses import replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.builtin.denoise.catalog import (
    BUILTIN_ID_TO_NAME,
    BUILTIN_METHOD_IDS,
    DenoiseMethodCatalog,
    DenoiseMethodEntry,
)
from bandscope.contracts.compute import TaskState
from bandscope.contracts.data import DataSnapshot, as_readonly
from bandscope.contracts.errors import BandScopeError, ErrorCode, StalePluginInstanceError
from bandscope.processing import denoise_config
from bandscope.processing.denoise_engines import DenoiseEngines

PIPELINE_SERVICE_ID = "builtin.denoise.pipeline"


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

    result = DenoiseEngines.apply_pipeline(inputs.get("data"), inputs.get("methods") or ())
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    if callable(progress):
        progress(1.0, "去噪完成")
    return result


def active_methods_from_nodes(nodes: Any, *, catalog: Optional[DenoiseMethodCatalog] = None) -> List[Dict[str, Any]]:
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
            # 保留缺失/外部节点供上层识别缺失步骤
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
                # 仅在算法可用且版本兼容时执行无界面参数校验；否则保留原始参数
                if not entry.available and preserve_unknown:
                    canonical_params = merged
                else:
                    # 内置方法延迟到 apply_async 才检查 data_shape，这里先保留合并参数（外部方法按 schema 规范化）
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

            # 未知/缺失的外部算法：原样保留位置、开关与原始参数；非法无命名空间旧字符串仍报错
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


def _canonical_signature(steps: Sequence[Mapping[str, Any]], skipped: Sequence[Mapping[str, Any]] = ()) -> str:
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


def _state_text(value: Any) -> str:
    if isinstance(value, TaskState):
        return value.value
    return str(getattr(value, "value", value) or "")


class SourceDenoisePipeline:
    """共享源级去噪管线服务（注册为 ``builtin.denoise.pipeline``）。"""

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
        self._nodes: List[Dict[str, Any]] = []
        self._active_methods: List[Dict[str, Any]] = []
        self._node_revision = 0
        self._signature = _canonical_signature(())
        self._committed_signature = _canonical_signature(())
        self._state = "idle"
        self._message = ""
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._cache: Dict[Tuple[str, int, str], np.ndarray] = {}
        self._cache_records: Dict[Tuple[str, int, str], Dict[str, Any]] = {}
        self._result: Optional[np.ndarray] = None
        self._execution_record: Optional[Dict[str, Any]] = None
        self._request_seq = 0
        self._active_request: Optional[Dict[str, Any]] = None
        self._active_handle: Any = None
        self._task_id = ""
        self._target_source_id = ""
        self._target_generation = -1
        self._stale_discarded = 0
        self._widgets: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._catalog_unsub = self._catalog.add_listener(self._on_catalog_changed)

    def register_catalog(self) -> None:
        """在插件激活时向内核扩展目录定义 ``ext.denoise_methods`` 并注册内置六种方法。"""
        self._catalog.register_with_kernel()

    @property
    def catalog(self) -> DenoiseMethodCatalog:
        return self._catalog

    def list_methods(self, *, available_only: bool = False) -> List[Dict[str, Any]]:
        """返回统一去噪方法目录（内置 + 外部贡献，含参数模式与不可用原因）。"""
        return [entry.to_dict() for entry in self._catalog.list_methods(available_only=available_only)]

    def _on_catalog_changed(self, event: Mapping[str, Any]) -> None:
        if self._closed:
            return
        self._emit("catalog_changed", {"catalog_event": dict(event)})

    # ------------------------------------------------------------------ 生命周期
    def health_check(self) -> bool:
        return not self._closed

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            handle = self._active_handle
            self._active_handle = None
            self._active_request = None
            self._listeners.clear()
            self._cache.clear()
            self._cache_records.clear()
            self._result = None
            self._execution_record = None
            self._target_source_id = ""
            self._target_generation = -1
            self._nodes = []
            self._active_methods = []
            widgets = list(self._widgets)
            self._widgets.clear()
            unsub = self._catalog_unsub
            self._catalog_unsub = lambda: None
        try:
            unsub()
        except Exception:
            pass
        if handle is not None:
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

    # ------------------------------------------------------------------ 缺失步骤诊断
    def _inspect_nodes(self, nodes: Sequence[Mapping[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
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
                        "reason": entry.unavailable_reason or f"去噪算法 {entry.display_name} 当前不可用",
                    }
                )
                continue
            ready.append({"node": node, "entry": entry})
        return ready, missing_enabled

    def missing_enabled_nodes(self) -> List[Dict[str, Any]]:
        with self._lock:
            nodes = copy.deepcopy(self._nodes)
        _, missing = self._inspect_nodes(nodes)
        return missing

    def has_unconfirmed_missing_steps(self) -> bool:
        """当前管线存在已启用的缺失节点且尚未经用户确认跳过生成结果。"""
        missing = self.missing_enabled_nodes()
        if not missing:
            return False
        with self._lock:
            rec = self._execution_record
            if rec is None:
                return True
            skipped_ids = {str(s.get("node_id") or "") for s in rec.get("skipped_steps", ())}
            missing_ids = {str(m.get("node_id") or "") for m in missing}
            return not missing_ids.issubset(skipped_ids)

    def execution_record(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._execution_record)

    # ------------------------------------------------------------------ 状态快照
    def info(self) -> Dict[str, Any]:
        if self._closed:
            return {"state": "closed", "message": "", "signature": "", "cache_size": 0}
        with self._lock:
            nodes = copy.deepcopy(self._nodes)
            rec = copy.deepcopy(self._execution_record)
            info_dict = {
                "state": self._state,
                "message": self._message,
                "signature": self._signature,
                "committed_signature": self._committed_signature,
                "node_revision": self._node_revision,
                "active_node_count": len(self._active_methods),
                "node_count": len(self._nodes),
                "cache_size": len(self._cache),
                "task_id": self._task_id,
                "result_shape": None if self._result is None else tuple(int(v) for v in self._result.shape),
                "stale_discarded": self._stale_discarded,
                "execution_record": rec,
            }
        _, missing = self._inspect_nodes(nodes)
        info_dict["missing_nodes"] = missing
        info_dict["has_missing_enabled"] = bool(missing)
        return info_dict

    def status(self) -> str:
        return str(self.info().get("state") or "")

    def current_nodes(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._nodes)

    def active_methods(self) -> List[Dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._active_methods)

    def signature(self) -> str:
        with self._lock:
            return self._signature

    def committed_signature(self) -> str:
        with self._lock:
            return self._committed_signature

    def node_revision(self) -> int:
        with self._lock:
            return self._node_revision

    def result_array(self) -> Optional[np.ndarray]:
        with self._lock:
            return self._result

    def cached_for(self, source_id: str, data_generation: int) -> Optional[np.ndarray]:
        if self._closed:
            return None
        with self._lock:
            key = (str(source_id or ""), int(data_generation), self._signature)
            return self._cache.get(key)

    def committed_for(self, source_id: str, data_generation: int) -> Optional[np.ndarray]:
        if self._closed:
            return None
        with self._lock:
            if self._result is None:
                return None
            key = (str(source_id or ""), int(data_generation), self._committed_signature)
            return self._cache.get(key)

    def targets_source(self, source_id: str, data_generation: int) -> bool:
        with self._lock:
            return (
                str(self._target_source_id or "") == str(source_id or "")
                and int(self._target_generation) == int(data_generation)
            )

    def cached_result(self, signature: Optional[str] = None) -> Optional[np.ndarray]:
        target = self._signature if signature is None else str(signature)
        with self._lock:
            for (source_id, generation, stored_signature), value in self._cache.items():
                if stored_signature == target:
                    return value
        return None

    def state_snapshot(self) -> Dict[str, Any]:
        """热重载/配方保存用纯 JSON 状态（保留所有节点，含缺失算法的原始参数与开关）。"""
        with self._lock:
            snapshot: Dict[str, Any] = {
                "schema_version": 1,
                "nodes": copy.deepcopy(self._nodes),
            }
            if self._execution_record is not None:
                snapshot["execution_record"] = copy.deepcopy(self._execution_record)
            return snapshot

    def restore_state(self, state: Mapping[str, Any]) -> None:
        self._guard()
        if not isinstance(state, Mapping):
            return
        try:
            ver = int(state.get("schema_version", 1) or 1)
            if ver not in (1, 2):
                return
        except (TypeError, ValueError):
            return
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
        with self._lock:
            self._nodes = normalized
            self._active_methods = active
            self._node_revision += 1
            self._signature = signature
            self._state = "idle"
            self._message = ""
            if isinstance(saved_record, Mapping):
                self._execution_record = copy.deepcopy(dict(saved_record))
        self._emit("state_changed")

    # ------------------------------------------------------------------ 管线编辑
    def set_pipeline(self, nodes: Any) -> Dict[str, Any]:
        self._guard()
        normalized = _normalize_pipeline_nodes(nodes or (), self._catalog, preserve_unknown=False)
        active = active_methods_from_nodes(normalized, catalog=self._catalog)
        signature = _canonical_signature(active)
        old_handle = None
        with self._lock:
            self._nodes = normalized
            self._active_methods = active
            self._node_revision += 1
            revision = self._node_revision
            self._signature = signature
            self._state = "pending"
            self._message = ""
            request = self._active_request
            if request is not None and request.get("signature") != signature:
                old_handle = self._active_handle
                self._active_handle = None
                self._active_request = None
        if old_handle is not None:
            try:
                old_handle.cancel()
            except Exception:
                pass
        self._emit("pipeline_edited")
        return {
            "ok": True,
            "code": "ok",
            "status": self._state,
            "signature": signature,
            "node_revision": revision,
            "node_count": len(normalized),
        }

    def _mark_error(
        self,
        message: str,
        *,
        code: str = "invalid_params",
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._state = "error"
            self._message = str(message)
            signature = self._signature
        self._emit("state_changed")
        out: Dict[str, Any] = {
            "ok": False,
            "code": str(code),
            "status": "error",
            "message": str(message),
            "signature": signature,
        }
        if extra:
            out.update(dict(extra))
        return out

    def apply_async(self, *, allow_skip_missing: bool = False) -> Dict[str, Any]:
        """验证当前管线并提交异步计算；存在已启用缺失算法时须经确认跳过。"""
        self._guard()
        with self._lock:
            nodes_copy = copy.deepcopy(self._nodes)
            revision = self._node_revision

        ready_items, missing_enabled = self._inspect_nodes(nodes_copy)
        if missing_enabled and not allow_skip_missing:
            names = "、".join(item["label"] for item in missing_enabled)
            return self._mark_error(
                f"去噪管线包含缺失或不可用的已启用步骤：{names}。请先安装对应插件，或显式确认跳过后再计算。",
                code=ErrorCode.MISSING_STEP_CONFIRMATION.value,
                extra={"missing_nodes": missing_enabled, "requires_skip_confirmation": True},
            )

        executed_meta = [
            {
                "id": str(item["node"].get("id") or ""),
                "label": item["entry"].legacy_name if item["entry"].is_builtin else item["entry"].display_name,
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

        if not ready_items:
            old_handle = None
            record = {
                "complete": not bool(skipped_meta),
                "executed_steps": [],
                "skipped_steps": skipped_meta,
                "source_id": self._target_source_id,
                "data_generation": self._target_generation,
                "signature": effective_signature,
                "recorded_at": time.time(),
            }
            with self._lock:
                old_handle = self._active_handle
                self._active_handle = None
                self._active_request = None
                self._cache.clear()
                self._cache_records.clear()
                self._result = None
                self._committed_signature = effective_signature
                self._execution_record = record
                self._state = "applied"
                self._message = ""
            if old_handle is not None:
                try:
                    old_handle.cancel()
                except Exception:
                    pass
            self._emit("state_changed")
            return {
                "ok": True,
                "code": "ok",
                "status": "applied",
                "signature": effective_signature,
                "task_id": "",
                "execution_record": copy.deepcopy(record),
            }

        data = self._data_service()
        compute = self._compute_service()
        if data is None or compute is None:
            return self._mark_error(
                "数据服务或计算服务不可用，无法执行去噪。",
                code="input_unavailable",
            )
        try:
            snapshot = data.capture_view_data(
                scope="source_raw", include_source_transforms=False
            )
        except Exception as exc:
            code = exc.code.value if isinstance(exc, BandScopeError) else "input_unavailable"
            with self._lock:
                self._state = "error"
                self._message = str(exc) or "无法获取源数据。"
            self._emit("state_changed")
            return {
                "ok": False,
                "code": code,
                "status": "error",
                "message": self._message,
                "signature": effective_signature,
            }

        source_array = as_readonly(np.asarray(getattr(snapshot, "array", snapshot)))
        shape = tuple(int(v) for v in source_array.shape)
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        scan = getattr(snapshot, "scan", None)

        # 按统一目录校验每个节点参数并解析当前实例代次句柄
        resolved_steps: List[Dict[str, Any]] = []
        handles_to_check: List[Any] = []
        involved_plugins: List[str] = []
        for idx, item in enumerate(ready_items):
            entry: DenoiseMethodEntry = item["entry"]
            node = item["node"]
            val = self._catalog.validate_params(
                entry,
                node.get("params") or {},
                data_shape=shape,
                source_version=str(node.get("param_version") or "") or None,
            )
            if not val.ok:
                return self._mark_error(f"{entry.display_name}：{val.error_message}")
            executed_meta[idx]["params"] = copy.deepcopy(val.params)
            handle = None
            if not entry.is_builtin:
                try:
                    handle = self._catalog.resolve_handle(entry)
                except Exception as exc:
                    return self._mark_error(f"{entry.display_name} 不可用：{exc}", code="plugin_provider_missing")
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

        effective_signature = _canonical_signature(executed_meta, skipped_meta)
        generation = int(getattr(snapshot, "data_generation", 0) or 0)
        source_id = str(getattr(snapshot, "source_id", "") or "")
        with self._lock:
            self._target_source_id = source_id
            self._target_generation = int(generation)
        cache_key = (source_id, generation, effective_signature)
        cached = None
        cached_record = None
        old_handle = None
        with self._lock:
            cached = self._cache.get(cache_key)
            cached_record = self._cache_records.get(cache_key)
            if cached is not None:
                old_handle = self._active_handle
                self._active_handle = None
                self._active_request = None
                self._result = cached
                self._committed_signature = effective_signature
                self._execution_record = copy.deepcopy(cached_record) if cached_record is not None else {
                    "complete": not bool(skipped_meta),
                    "executed_steps": executed_meta,
                    "skipped_steps": skipped_meta,
                    "source_id": source_id,
                    "data_generation": generation,
                    "signature": effective_signature,
                    "recorded_at": time.time(),
                }
                self._state = "applied"
                self._message = ""
                self._task_id = ""
            else:
                self._request_seq += 1
                token = self._request_seq
                request = {
                    "token": token,
                    "signature": effective_signature,
                    "source_id": source_id,
                    "generation": generation,
                    "node_revision": revision,
                    "handles": tuple(handles_to_check),
                    "executed_steps": copy.deepcopy(executed_meta),
                    "skipped_steps": copy.deepcopy(skipped_meta),
                }
                old_handle = self._active_handle
                self._active_handle = None
                self._active_request = request
                self._state = "running"
                self._message = ""
                self._task_id = ""
        if old_handle is not None:
            try:
                old_handle.cancel()
            except Exception:
                pass
        if cached is not None:
            self._emit("state_changed")
            self._emit("pipeline_applied")
            return {
                "ok": True,
                "code": "ok",
                "status": "applied",
                "signature": effective_signature,
                "task_id": "",
                "cached": True,
                "execution_record": self.execution_record(),
            }
        self._emit("state_changed")

        def on_finished(handle: Any) -> None:
            self._on_task_finished(request, handle)

        task_params: Dict[str, Any] = {"signature": effective_signature}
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
                    "methods": copy.deepcopy(executed_meta),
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
                if self._active_request is request:
                    self._active_request = None
                    self._state = "error"
                    self._message = str(exc) or "提交去噪任务失败。"
            self._emit("state_changed")
            return {
                "ok": False,
                "code": getattr(getattr(exc, "code", None), "value", "task_busy"),
                "status": "error",
                "message": str(exc) or "提交去噪任务失败。",
                "signature": effective_signature,
            }
        task_id = str(getattr(handle, "task_id", "") or "")
        with self._lock:
            if self._active_request is request:
                self._active_handle = handle
                self._task_id = task_id
            snapshot_info = {
                "state": self._state,
                "message": self._message,
                "signature": effective_signature,
                "task_id": self._task_id,
            }
            already_finished = self._active_request is not request
        if not already_finished:
            self._emit("state_changed")
        return {
            "ok": snapshot_info["state"] != "error" if already_finished else True,
            "code": "ok" if snapshot_info["state"] != "error" else "invalid_params",
            "status": snapshot_info["state"],
            "message": snapshot_info["message"],
            "signature": effective_signature,
            "task_id": task_id,
            "execution_record": self.execution_record() if already_finished else None,
        }

    # ------------------------------------------------------------------ 任务完成
    def _on_task_finished(self, request: Dict[str, Any], handle: Any) -> None:
        with self._lock:
            if self._closed or self._active_request is not request:
                if not self._closed:
                    self._stale_discarded += 1
                return
            if int(request.get("node_revision", -1)) != self._node_revision:
                self._active_request = None
                self._active_handle = None
                self._stale_discarded += 1
                return
            self._active_request = None
            self._active_handle = None

        # 核对本次用到的所有外部受控句柄是否仍属有效实例代次
        for ext_handle in request.get("handles") or ():
            valid_fn = getattr(ext_handle, "is_valid", None)
            if callable(valid_fn) and not valid_fn():
                with self._lock:
                    self._stale_discarded += 1
                self._finish_failure("去噪算法提供者已重载或停用，旧任务结果已作废。")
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
                self._finish_failure(str(exc) or "去噪结果不可用。")
                return
            try:
                array = np.ascontiguousarray(value, dtype=np.float32)
            except Exception as exc:
                self._finish_failure(f"去噪结果无法转换为数值数组：{exc}")
                return
            array.setflags(write=False)
            key = (request["source_id"], int(request["generation"]), request["signature"])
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
                self._cache[key] = array
                self._cache_records[key] = record
                self._result = array
                self._committed_signature = request["signature"]
                self._execution_record = copy.deepcopy(record)
                self._state = "applied"
                self._message = ""
            self._emit("state_changed")
            self._emit("pipeline_applied")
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
        self._finish_failure(message)

    @staticmethod
    def _call_succeeded(handle: Any) -> bool:
        try:
            handle.result(timeout=0.0)
            return True
        except Exception:
            return False

    def _finish_failure(self, message: str) -> None:
        with self._lock:
            if self._closed:
                return
            self._state = "error"
            self._message = str(message)
        self._emit("state_changed")

    # ------------------------------------------------------------------ 广播
    def _emit(self, event: str, extra: Optional[Mapping[str, Any]] = None) -> None:
        if self._closed:
            return
        info = self.info()
        payload: Dict[str, Any] = {"event": str(event)}
        payload.update(info)
        if extra:
            payload.update(dict(extra))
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
    """``ext.source_transforms`` 贡献项：把已提交的共享去噪缓存一次性接入源级抓取。"""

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
            return pipeline.committed_for(source_id, data_generation) is not None
        except Exception:
            return False

    def transform(self, snapshot: DataSnapshot) -> DataSnapshot:
        pipeline = self._pipeline
        if pipeline is None or not isinstance(snapshot, DataSnapshot):
            return snapshot
        try:
            if not pipeline.health_check():
                return snapshot
            # 防止重复应用同一已提交去噪结果
            meta = dict(snapshot.metadata) if isinstance(snapshot.metadata, Mapping) else {}
            applied_ids = meta.get("applied_source_transforms") or ()
            if self.transform_id in applied_ids:
                return snapshot
            cached = pipeline.committed_for(snapshot.source_id, snapshot.data_generation)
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
            exec_rec = pipeline.execution_record()
            if exec_rec is not None:
                meta["denoise_execution"] = exec_rec
            return replace(
                snapshot,
                array=np.ascontiguousarray(new_array, dtype=np.float32),
                metadata=meta,
            )
        except Exception:
            return snapshot


__all__ = [
    "PIPELINE_SERVICE_ID",
    "SourceDenoisePipeline",
    "DenoiseSourceTransform",
    "_denoise_task",
    "active_methods_from_nodes",
]
