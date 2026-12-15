# -*- coding: utf-8 -*-
"""``builtin.denoise`` 的共享源级去噪管线（纯模型，零 Qt/VTK 导入）。

职责：
- 维护源级共享管线节点（与页面无关，所有派生页共享同一结果）；
- 以 ``(source_id, data_generation, signature)`` 为键缓存只读去噪数组；
- 通过 ``IComputeService.submit_task`` 异步计算，按请求代次丢弃过期/被取代结果；
- 停用时取消活动任务、清空缓存并释放已创建的去噪卡片控件。
"""
from __future__ import annotations

import copy
import threading
import weakref
from dataclasses import replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.compute import TaskState
from bandscope.contracts.data import DataSnapshot
from bandscope.contracts.errors import BandScopeError, StalePluginInstanceError
from bandscope.processing import denoise_config
from bandscope.processing.denoise_engines import DenoiseEngines

PIPELINE_SERVICE_ID = "builtin.denoise.pipeline"


def _denoise_task(inputs: Mapping[str, Any], params: Mapping[str, Any], cancel: Any = None, progress: Any = None) -> Any:
    """模块级后台任务入口：在计算服务线程中执行去噪流水线。"""

    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    if callable(progress):
        progress(0.0, "开始去噪")
    result = DenoiseEngines.apply_pipeline(inputs.get("data"), inputs.get("methods") or ())
    if cancel is not None:
        checker = getattr(cancel, "raise_if_cancelled", None)
        if callable(checker):
            checker()
    if callable(progress):
        progress(1.0, "去噪完成")
    return result


def active_methods_from_nodes(nodes: Any) -> List[Dict[str, Any]]:
    """从规范化节点导出启用的方法规格（禁用节点与 None 不参与计算）。"""

    active: List[Dict[str, Any]] = []
    for node in nodes or ():
        if not isinstance(node, Mapping):
            continue
        if not bool(node.get("enabled", True)):
            continue
        label = node.get("label") or node.get("method") or node.get("name")
        if label is None:
            continue
        canonical = denoise_config.canonical_method_name(label)
        if canonical == "None":
            continue
        active.append(
            {
                "id": str(node.get("id") or ""),
                "label": canonical,
                "params": copy.deepcopy(dict(node.get("params") or {})),
            }
        )
    return active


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
    ) -> None:
        self._ctx = ctx
        self._plugin_id = str(plugin_id or "builtin.denoise")
        self._fixed_data = data_service
        self._fixed_compute = compute_service
        self._lock = threading.RLock()
        self._closed = False
        self._nodes: List[Dict[str, Any]] = []
        self._active_methods: List[Dict[str, Any]] = []
        self._signature = repr([])
        self._committed_signature = repr([])
        self._state = "idle"
        self._message = ""
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._cache: Dict[Tuple[str, int, str], np.ndarray] = {}
        self._result: Optional[np.ndarray] = None
        self._request_seq = 0
        self._active_request: Optional[Dict[str, Any]] = None
        self._active_handle: Any = None
        self._task_id = ""
        self._target_source_id = ""
        self._target_generation = -1
        self._stale_discarded = 0
        self._widgets: "weakref.WeakSet[Any]" = weakref.WeakSet()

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
            self._result = None
            self._target_source_id = ""
            self._target_generation = -1
            self._nodes = []
            self._active_methods = []
            widgets = list(self._widgets)
            self._widgets.clear()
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

    # ------------------------------------------------------------------ 状态快照
    def info(self) -> Dict[str, Any]:
        if self._closed:
            return {"state": "closed", "message": "", "signature": "", "cache_size": 0}
        with self._lock:
            return {
                "state": self._state,
                "message": self._message,
                "signature": self._signature,
                "committed_signature": self._committed_signature,
                "active_node_count": len(self._active_methods),
                "node_count": len(self._nodes),
                "cache_size": len(self._cache),
                "task_id": self._task_id,
                "result_shape": None if self._result is None else tuple(int(v) for v in self._result.shape),
                "stale_discarded": self._stale_discarded,
            }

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

    def result_array(self) -> Optional[np.ndarray]:
        with self._lock:
            return self._result

    def cached_for(self, source_id: str, data_generation: int) -> Optional[np.ndarray]:
        """按 (source_id, data_generation, 当前草稿签名) 命中缓存时返回只读去噪数组。"""
        if self._closed:
            return None
        with self._lock:
            key = (str(source_id or ""), int(data_generation), self._signature)
            return self._cache.get(key)

    def committed_for(self, source_id: str, data_generation: int) -> Optional[np.ndarray]:
        """按 (source_id, data_generation, 已提交签名) 返回已应用的只读结果。

        编辑草稿会改变 signature()，但在新签名真正计算完成并提交前，
        committed_signature 与 result_array 仍指向旧结果；源级变换必须
        读取这一份已提交结果，不能在刷新时回退到原始数据。
        """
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
        """热重载/恢复用纯 JSON 状态。"""

        with self._lock:
            return {"schema_version": 1, "nodes": copy.deepcopy(self._nodes)}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        self._guard()
        if not isinstance(state, Mapping):
            return
        try:
            if int(state.get("schema_version", 0) or 0) != 1:
                return
        except (TypeError, ValueError):
            return
        nodes = state.get("nodes")
        if not isinstance(nodes, list):
            return
        try:
            normalized = denoise_config.normalize_denoise_nodes(nodes)
        except ValueError:
            return
        active = active_methods_from_nodes(normalized)
        signature = repr(active)
        with self._lock:
            self._nodes = normalized
            self._active_methods = active
            self._signature = signature
            self._state = "idle"
            self._message = ""
        self._emit("state_changed")

    # ------------------------------------------------------------------ 管线编辑
    def set_pipeline(self, nodes: Any) -> Dict[str, Any]:
        self._guard()
        normalized = denoise_config.normalize_denoise_nodes(nodes or ())
        active = active_methods_from_nodes(normalized)
        signature = repr(active)
        old_handle = None
        with self._lock:
            self._nodes = normalized
            self._active_methods = active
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
            "node_count": len(normalized),
        }

    def _mark_error(self, message: str, *, code: str = "invalid_params") -> Dict[str, Any]:
        with self._lock:
            self._state = "error"
            self._message = str(message)
            signature = self._signature
        self._emit("state_changed")
        return {
            "ok": False,
            "code": str(code),
            "status": "error",
            "message": str(message),
            "signature": signature,
        }

    def apply_async(self) -> Dict[str, Any]:
        """验证当前管线并提交异步计算；立即返回回执，不阻塞界面。"""

        self._guard()
        with self._lock:
            active = copy.deepcopy(self._active_methods)
            signature = self._signature
        if not active:
            old_handle = None
            with self._lock:
                old_handle = self._active_handle
                self._active_handle = None
                self._active_request = None
                self._cache.clear()
                self._result = None
                self._committed_signature = signature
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
                "signature": signature,
                "task_id": "",
            }

        data = self._data_service()
        compute = self._compute_service()
        if data is None or compute is None:
            return self._mark_error(
                "数据服务或计算服务不可用，无法执行去噪。",
                code="input_unavailable",
            )
        try:
            # 计算输入必须是未变换的原始体：source_raw 口径默认已应用已提交的源级变换，
            # 若在此处取已变换结果，「改参数后再次应用」会把上一次结果当输入（二次去噪）。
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
                "signature": signature,
            }
        source_array = np.asarray(getattr(snapshot, "array", snapshot))
        shape = tuple(int(v) for v in source_array.shape)
        for method in active:
            try:
                DenoiseEngines.validate_method(method["label"], method["params"], shape)
            except ValueError as exc:
                return self._mark_error(f"{method['label']}：{exc}")
        generation = int(getattr(snapshot, "data_generation", 0) or 0)
        source_id = str(getattr(snapshot, "source_id", "") or "")
        with self._lock:
            self._target_source_id = source_id
            self._target_generation = int(generation)
        cache_key = (source_id, generation, signature)
        cached = None
        old_handle = None
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                old_handle = self._active_handle
                self._active_handle = None
                self._active_request = None
                self._result = cached
                self._committed_signature = signature
                self._state = "applied"
                self._message = ""
                self._task_id = ""
            else:
                self._request_seq += 1
                token = self._request_seq
                request = {
                    "token": token,
                    "signature": signature,
                    "source_id": source_id,
                    "generation": generation,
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
                "signature": signature,
                "task_id": "",
                "cached": True,
            }
        self._emit("state_changed")

        def on_finished(handle: Any) -> None:
            self._on_task_finished(request, handle)

        try:
            handle = compute.submit_task(
                _denoise_task,
                inputs={"data": source_array, "methods": copy.deepcopy(active)},
                params={"signature": signature},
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
                "signature": signature,
            }
        task_id = str(getattr(handle, "task_id", "") or "")
        with self._lock:
            if self._active_request is request:
                self._active_handle = handle
                self._task_id = task_id
            snapshot_info = {
                "state": self._state,
                "message": self._message,
                "signature": signature,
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
            "signature": signature,
            "task_id": task_id,
        }

    # ------------------------------------------------------------------ 任务完成
    def _on_task_finished(self, request: Dict[str, Any], handle: Any) -> None:
        with self._lock:
            if self._closed or self._active_request is not request:
                if not self._closed:
                    self._stale_discarded += 1
                return
            self._active_request = None
            self._active_handle = None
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
            with self._lock:
                self._cache[key] = array
                self._result = array
                self._committed_signature = request["signature"]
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
            except Exception:  # noqa: BLE001 - 单个监听器异常不得打断任务完成
                pass
        publisher = getattr(self._ctx, "publish", None)
        if callable(publisher):
            try:
                publisher(f"{self._plugin_id}.{event}", dict(payload))
            except Exception:
                pass


class DenoiseSourceTransform:
    """``ext.source_transforms`` 贡献项：把共享去噪缓存接入数据服务的源级抓取。

    命中 ``(source_id, data_generation, 当前签名)`` 缓存时返回新的只读快照；
    尚未算完、已停用或形状不匹配时回退原始只读体（返回原快照）。
    """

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
                metadata = snapshot.metadata if isinstance(snapshot.metadata, Mapping) else {}
                aggregation = str(metadata.get("aggregation") or "")
                value = None
                if aggregation == "time_interval_sum":
                    time_range = metadata.get("time_range")
                    if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
                        low, high = sorted((int(time_range[0]), int(time_range[1])))
                        low = max(0, min(result_array.shape[3] - 1, low))
                        high = max(0, min(result_array.shape[3] - 1, high))
                        value = np.sum(
                            result_array[..., low : high + 1], axis=3, dtype=np.float32
                        )
                if value is None:
                    raw_index = metadata.get("frame_index", snapshot.frame_index)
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
            return replace(snapshot, array=np.ascontiguousarray(new_array, dtype=np.float32))
        except Exception:
            return snapshot


__all__ = [
    "PIPELINE_SERVICE_ID",
    "SourceDenoisePipeline",
    "DenoiseSourceTransform",
    "_denoise_task",
    "active_methods_from_nodes",
]
