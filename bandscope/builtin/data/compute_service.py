"""Background compute scheduler implementing ``IComputeService`` (``core.compute``).

One daemon worker pool executes tasks submitted by plugins.  Every task carries
its ``owner_plugin_id`` and ``data_generation``; generation changes, owner sealing
and service shutdown cancel the token immediately and discard every late result.
Resource budgets (512 MiB / 200k curve points / 12 curves / 4M map cells) are
checked before a task is materialised and again on its output.
"""
from __future__ import annotations

import copy
import inspect
import logging
import math
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import fields, is_dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.builtin.data.cancellation import (
    CooperativeCancelToken,
    is_cancellation_error,
)
from bandscope.contracts.compute import (
    DEFAULT_RESOURCE_BUDGET,
    ResourceBudget,
    TaskState,
)
from bandscope.contracts.data import Curve, DataKind, DataScope, DataSnapshot, Map2D, Volume3D, Volume4D
from bandscope.contracts.errors import (
    BandScopeError,
    ErrorCode,
    ResourceLimitError,
    StalePluginInstanceError,
    TaskCancelledError,
    TaskTimeoutError,
)
from bandscope.contracts.plugin import ExtensionContributionHandle
from bandscope.processing.compute_backends import BackendManager, ComputeJob

#: 计算后端切换事件（命名空间 data.* 归属 core.data，随附 data 插件可发布）。
EVENT_COMPUTE_BACKEND_CHANGED = "data.compute_backend_changed"

TERMINAL_STATES = (
    TaskState.SUCCEEDED,
    TaskState.FAILED,
    TaskState.CANCELLED,
    TaskState.TIMEOUT,
)
OUTPUT_HINT_KEYS = (
    "estimated_output_bytes",
    "estimated_output_cells",
    "estimated_output_curves",
    "estimated_output_curve_points",
)


class _BudgetCounter:
    """Recursive resource estimator for inputs, params and outputs."""

    def __init__(self, budget: ResourceBudget, label: str) -> None:
        self.budget = budget
        self.label = label
        self.bytes_used = 0
        self.max_curve_points = 0
        self.max_curves = 0
        self.max_map_cells = 0
        self._seen_arrays = set()
        self._seen_objects = set()

    def add_bytes(self, nbytes: int, field: str) -> None:
        self.bytes_used += max(0, int(nbytes))
        if self.bytes_used > int(self.budget.max_bytes):
            raise ResourceLimitError(
                f"{self.label} 估算占用 {self.bytes_used} 字节，超过上限 {self.budget.max_bytes}。",
                details={
                    "field": field,
                    "bytes": int(self.bytes_used),
                    "limit": int(self.budget.max_bytes),
                },
            )

    def check_curve_points(self, points: int, field: str) -> None:
        points = max(0, int(points))
        self.max_curve_points = max(self.max_curve_points, points)
        if points > int(self.budget.max_curve_points):
            raise ResourceLimitError(
                f"{self.label} 曲线点数 {points} 超过上限 {self.budget.max_curve_points}。",
                details={
                    "field": field,
                    "points": points,
                    "limit": int(self.budget.max_curve_points),
                },
            )

    def check_curves(self, count: int, field: str) -> None:
        count = max(0, int(count))
        self.max_curves = max(self.max_curves, count)
        if count > int(self.budget.max_curves):
            raise ResourceLimitError(
                f"{self.label} 曲线组条数 {count} 超过上限 {self.budget.max_curves}。",
                details={"field": field, "curves": count, "limit": int(self.budget.max_curves)},
            )

    def check_map_cells(self, cells: int, field: str) -> None:
        cells = max(0, int(cells))
        self.max_map_cells = max(self.max_map_cells, cells)
        if cells > int(self.budget.max_map2d_cells):
            raise ResourceLimitError(
                f"{self.label} 二维网格 {cells} 单元格超过上限 {self.budget.max_map2d_cells}。",
                details={
                    "field": field,
                    "cells": cells,
                    "limit": int(self.budget.max_map2d_cells),
                },
            )

    def walk(self, value: Any, *, skip_keys: Tuple[str, ...] = (), depth: int = 0) -> None:
        if value is None or depth > 32:
            return
        if isinstance(value, (str, bytes, bytearray, bool, int, float, complex, np.generic)):
            return
        if isinstance(value, np.ndarray):
            key = id(value)
            if key not in self._seen_arrays:
                self._seen_arrays.add(key)
                self.add_bytes(int(value.nbytes), "bytes")
            return
        key = id(value)
        if isinstance(value, DataSnapshot):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            self.walk(value.array, depth=depth + 1)
            if value.mask is not None:
                self.walk(value.mask, depth=depth + 1)
            if value.kind is DataKind.CURVE_1D:
                self.check_curve_points(int(value.array.size), "curve_points")
            elif value.kind is DataKind.MAP_2D:
                self.check_map_cells(int(value.array.size), "map2d_cells")
            if value.scan is not None:
                self.walk(value.scan.values, depth=depth + 1)
            for axis in value.axes:
                self.walk(axis.values, depth=depth + 1)
            return
        if isinstance(value, Curve):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            self.check_curve_points(
                max(int(np.asarray(value.x).size), int(np.asarray(value.y).size)),
                "curve_points",
            )
            self.walk(value.x, depth=depth + 1)
            self.walk(value.y, depth=depth + 1)
            return
        if isinstance(value, Map2D):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            self.check_map_cells(int(np.asarray(value.array).size), "map2d_cells")
            self.walk(value.array, depth=depth + 1)
            self.walk(value.x.values, depth=depth + 1)
            self.walk(value.y.values, depth=depth + 1)
            return
        if isinstance(value, (Volume3D, Volume4D)):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            self.walk(value.array, depth=depth + 1)
            for axis in value.axes:
                self.walk(axis.values, depth=depth + 1)
            scan = getattr(value, "scan", None)
            if scan is not None:
                self.walk(scan.values, depth=depth + 1)
            return
        if isinstance(value, Mapping):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            for item_key, item in value.items():
                text = str(item_key)
                if text in skip_keys:
                    continue
                if text == "curves" and isinstance(item, (list, tuple)):
                    self.check_curves(len(item), "curves")
                self.walk(item, depth=depth + 1)
            return
        if isinstance(value, (list, tuple, set, frozenset)):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            items = list(value)
            if items and all(isinstance(item, Curve) for item in items):
                self.check_curves(len(items), "curves")
            for item in items:
                self.walk(item, depth=depth + 1)
            return
        if is_dataclass(value) and not isinstance(value, type):
            if key in self._seen_objects:
                return
            self._seen_objects.add(key)
            for item in fields(value):
                if item.name.startswith("_"):
                    continue
                self.walk(getattr(value, item.name, None), depth=depth + 1)
            return


def _number_hint(params: Mapping[str, Any], key: str) -> Optional[float]:
    if key not in params or params[key] is None:
        return None
    value = params[key]
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating)):
        raise BandScopeError(ErrorCode.INVALID_PARAMS, f"资源提示 {key} 必须是数字。")
    try:
        number = float(value)
    except OverflowError:
        raise BandScopeError(ErrorCode.INVALID_PARAMS, f"资源提示 {key} 必须是非负有限数。") from None
    if not math.isfinite(number) or number < 0:
        raise BandScopeError(ErrorCode.INVALID_PARAMS, f"资源提示 {key} 必须是非负有限数。")
    return number


def check_inputs_budget(inputs: Mapping[str, Any], params: Mapping[str, Any], budget: ResourceBudget) -> _BudgetCounter:
    counter = _BudgetCounter(budget, "inputs")
    if inputs:
        counter.walk(inputs)
    if params:
        counter.walk(params, skip_keys=OUTPUT_HINT_KEYS)
        hints = (
            ("estimated_output_bytes", int(budget.max_bytes), "estimated output bytes"),
            ("estimated_output_cells", int(budget.max_map2d_cells), "estimated output cells"),
            ("estimated_output_curves", int(budget.max_curves), "estimated output curves"),
            ("estimated_output_curve_points", int(budget.max_curve_points), "estimated output curve points"),
        )
        for key, limit, description in hints:
            number = _number_hint(params, key)
            if number is not None and number > limit:
                raise ResourceLimitError(
                    f"{description} 估算 {int(number)} 超过上限 {limit}。",
                    details={"field": key, "value": int(number), "limit": limit},
                )
    return counter


def validate_output_budget(value: Any, budget: ResourceBudget) -> None:
    counter = _BudgetCounter(budget, "outputs")
    counter.walk(value, depth=0)


def _invoke_fn(fn, inputs, params, cancel, progress):
    """Call worker functions in either documented shape.

    ``fn(inputs, params, cancel, progress)`` is canonical; functions declared with
    two positional parameters receive ``(cancel, progress)`` for compatibility with
    the legacy numeric-action convention.
    """
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(inputs, params, cancel, progress)
    positional = []
    variadic = False
    keyword_only = []
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            variadic = True
        elif parameter.kind is inspect.Parameter.VAR_KEYWORD:
            pass
        elif parameter.kind is inspect.Parameter.KEYWORD_ONLY:
            keyword_only.append(parameter)
        else:
            positional.append(parameter)
    if variadic or len(positional) >= 4:
        return fn(inputs, params, cancel, progress)
    if len(positional) == 3:
        return fn(inputs, params, cancel)
    if len(positional) == 2:
        return fn(cancel, progress)
    if len(positional) == 1:
        return fn(cancel)
    if keyword_only:
        available = {
            "inputs": inputs,
            "params": params,
            "cancel": cancel,
            "progress": progress,
        }
        kwargs = {
            parameter.name: available[parameter.name]
            for parameter in keyword_only
            if parameter.name in available
        }
        return fn(**kwargs)
    return fn()


def _error_code_of(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    value = getattr(code, "value", code)
    if value is not None and str(value) in {item.value for item in ErrorCode}:
        return str(value)
    if isinstance(exc, (ValueError, TypeError)):
        return ErrorCode.INVALID_PARAMS.value
    return ErrorCode.OUTPUT_VALIDATION_FAILED.value


def _detached_error(exc: BaseException) -> BaseException:
    """Keep type, args and diagnostic fields without retaining execution frames."""
    if isinstance(exc, BandScopeError):
        # BandScopeError.args only contains the message, not the mandatory code.
        clone = BaseException.__new__(type(exc), *exc.args)
        clone.__dict__.update(vars(exc))
        return clone
    try:
        return copy.copy(exc)
    except Exception:
        # Third-party exceptions may not support reconstruction from .args.
        exc.__context__ = exc.__cause__ = None
        return exc.with_traceback(None)


def _sourceless_page_id(inputs: Mapping[str, Any], params: Mapping[str, Any], generation: int) -> Optional[str]:
    """A standalone page has no live source. Generation zero alone is not sufficient."""
    if "__sourceless_page_id__" not in params:
        return None
    page_id = params["__sourceless_page_id__"]
    snapshot = inputs.get("snapshot")
    if (
        not isinstance(page_id, str) or not page_id.strip() or generation != 0
        or not isinstance(snapshot, DataSnapshot) or snapshot.page_id != page_id
        or snapshot.scope not in (DataScope.PAGE_RAW, DataScope.DISPLAYED_CURRENT)
        or snapshot.source_id != "" or snapshot.block_source is not None
        or isinstance(snapshot.data_generation, bool)
        or not isinstance(snapshot.data_generation, (int, np.integer)) or snapshot.data_generation != 0
    ):
        raise BandScopeError(ErrorCode.INVALID_PARAMS, "无源计算需要同一页面、无来源且代次为 0 的页面快照。")
    return page_id


class ComputeTaskHandle:
    """Task handle returned by :meth:`LocalComputeService.submit_task``."""

    def __init__(
        self,
        service: "LocalComputeService",
        task_id: str,
        *,
        fn: Callable,
        inputs: Mapping[str, Any],
        params: Mapping[str, Any],
        title: str,
        owner_plugin_id: str,
        data_generation: int,
        timeout: Optional[float],
        heavy: bool,
        on_finished: Optional[Callable],
    ) -> None:
        self._service = service
        self._task_id = str(task_id)
        self._fn = fn
        self._inputs = inputs
        self._params = params
        self.title = str(title or "")
        self.owner_plugin_id = str(owner_plugin_id)
        self.data_generation = int(data_generation)
        self._sourceless_page_id = _sourceless_page_id(inputs, params, self.data_generation)
        self.timeout = timeout
        self.heavy = bool(heavy)
        self._on_finished = on_finished if callable(on_finished) else None
        self._state = TaskState.QUEUED
        self._error_code = ""
        self._error_message = ""
        self._error_exception: Optional[BaseException] = None
        self._result_value: Any = None
        self._progress_fraction = 0.0
        self._progress_message = ""
        self._cancel_token = CooperativeCancelToken()
        self._done_event = threading.Event()
        self._exited_event = threading.Event()
        self._in_worker = False
        self._in_callback = False
        # Worker and callback may run concurrently on different threads. Both
        # must see the submitting caller's identity, scope and revocation check.
        self._context = copy_context()
        raw_involved = params.get("__involved_plugins__", ())
        if not isinstance(raw_involved, (list, tuple, set, frozenset)):
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "计算参与方必须为插件 ID 或受控贡献句柄的集合。")
        involved = {str(owner_plugin_id)}
        contributions = []
        for item in raw_involved:
            if isinstance(item, ExtensionContributionHandle):
                contributions.append(item)
                item = item.owner_plugin_id
            if not isinstance(item, str) or not item.strip():
                raise BandScopeError(ErrorCode.INVALID_PARAMS, "计算参与方缺少有效插件 ID。")
            involved.add(item.strip())
        self.involved_plugins: Tuple[str, ...] = tuple(sorted(involved))
        self._contributions = tuple(contributions)
        self._participant_versions: Dict[str, int] = {}
        self.created_at = service._clock()
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None

    @property
    def task_id(self) -> str:
        return self._task_id

    @property
    def cancel_token(self) -> CooperativeCancelToken:
        return self._cancel_token

    @property
    def error_code(self) -> str:
        with self._service._lock:
            return self._error_code

    @property
    def error_message(self) -> str:
        with self._service._lock:
            return self._error_message

    @property
    def progress_fraction(self) -> float:
        with self._service._lock:
            return float(self._progress_fraction)

    @property
    def progress_message(self) -> str:
        with self._service._lock:
            return self._progress_message

    def cancel(self) -> None:
        self._service._cancel_handle(self, code=ErrorCode.CANCELLED.value, message="任务已取消。")

    def done(self) -> bool:
        with self._service._lock:
            return self._state in TERMINAL_STATES

    def state(self) -> TaskState:
        with self._service._lock:
            return self._state

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._done_event.wait(None if timeout is None else max(0.0, float(timeout)))

    def progress(self) -> Tuple[float, str]:
        with self._service._lock:
            return float(self._progress_fraction), self._progress_message

    def result(self, *, timeout: Optional[float] = None) -> Any:
        if not self._done_event.wait(None if timeout is None else max(0.0, float(timeout))):
            raise TaskTimeoutError("等待任务结果超时。")
        return self._service._result_or_raise(self)

    def snapshot(self) -> Dict[str, Any]:
        with self._service._lock:
            return {
                "task_id": self._task_id,
                "title": self.title,
                "owner_plugin_id": self.owner_plugin_id,
                "data_generation": self.data_generation,
                "state": self._state.value,
                "error_code": self._error_code,
                "error_message": self._error_message,
                "progress": float(self._progress_fraction),
                "progress_message": self._progress_message,
                "heavy": self.heavy,
                "timeout": self.timeout,
                "cancelled": self._cancel_token.cancelled,
            }


class LocalComputeService:
    """``IComputeService`` implementation with a bounded background queue."""

    def __init__(
        self,
        *,
        backend_manager: Optional[BackendManager] = None,
        backend_mode: str = "Auto",
        max_workers: int = 4,
        max_heavy: int = 2,
        budget: Optional[ResourceBudget] = None,
        generation_checker: Optional[Callable[[int], bool]] = None,
        logger: Optional[logging.Logger] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._budget = budget if isinstance(budget, ResourceBudget) else DEFAULT_RESOURCE_BUDGET
        self._manager = backend_manager or BackendManager(backend_mode, budget=self._budget)
        # 启动即按实际后端同步 CUDA 显示映射：过去只在显式切换后端时才同步，同一配置
        # （Auto + 有 N 卡）在「启动」与「切换过一次」两种情况下会走不同路径。
        self._sync_gpu_display(str(self._manager.selected_backend_name()))
        self._max_workers = max(1, int(max_workers))
        self._max_heavy = max(1, int(max_heavy))
        self._executor = ThreadPoolExecutor(
            max_workers=self._max_workers, thread_name_prefix="bandscope-compute"
        )
        self._heavy_slots = threading.Semaphore(self._max_heavy)
        self._logger = logger or logging.getLogger("bandscope.builtin.data.compute")
        self._clock = clock
        self._lock = threading.RLock()
        # A cancelled worker may still be running plugin code. Keep it visible
        # to drain/preview until both the worker and its callback have returned.
        self._tasks: Dict[str, ComputeTaskHandle] = {}
        self._invalidated_generations: set = set()
        self._sealed_owners: set = set()
        self._sealed_versions: Dict[str, int] = {}
        self._paused_owners: set = set()
        self._generation_checker = generation_checker
        self._backend_change_listener: Optional[Callable[[Mapping[str, Any]], None]] = None
        self._closed = False
        self._stop_event = threading.Event()
        self._watchdog = threading.Thread(
            target=self._watchdog_loop,
            name="bandscope-compute-watchdog",
            daemon=True,
        )
        self._watchdog.start()

    # -- configuration ----------------------------------------------------

    @property
    def budget(self) -> ResourceBudget:
        return self._budget

    @property
    def is_closed(self) -> bool:
        return self._closed

    def set_generation_checker(self, checker: Optional[Callable[[int], bool]]) -> None:
        with self._lock:
            self._generation_checker = checker

    def set_backend_change_listener(
        self, listener: Optional[Callable[[Mapping[str, Any]], None]]
    ) -> None:
        with self._lock:
            self._backend_change_listener = listener if callable(listener) else None

    @staticmethod
    def _clear_backend_dependent_caches(manager: Any) -> None:
        try:
            manager.clear_caches()
        except Exception:
            pass
        try:
            manager.last_fallback_error = None
        except Exception:
            pass
        try:
            from bandscope.processing.local_enhancement import clear_range_cache

            clear_range_cache()
        except Exception:
            pass

    @staticmethod
    def _sync_gpu_display(active_backend: str) -> bool:
        try:
            from bandscope.processing import gpu_display

            gpu_display.reset()
            return bool(gpu_display.set_enabled(active_backend == "NVIDIA GPU"))
        except Exception:
            return False

    def set_backend_mode(self, mode: str) -> str:
        """切换计算后端；变化时清缓存、同步 GPU 显示并通知订阅方刷新。"""
        with self._lock:
            previous_mode = str(self._manager.mode)
            previous_active = str(self._manager.selected_backend_name())
            selected = str(self._manager.set_mode(mode))
            active = str(self._manager.selected_backend_name())
            changed = (selected != previous_mode) or (active != previous_active)
            listener = self._backend_change_listener
            info = None
            if changed:
                self._clear_backend_dependent_caches(self._manager)
                gpu_enabled = self._sync_gpu_display(active)
                info = {
                    "mode": selected,
                    "previous_mode": previous_mode,
                    "active_backend": active,
                    "previous_active_backend": previous_active,
                    "gpu_display": bool(gpu_enabled),
                    "status_text": f"后端计算：{active}",
                }
        if info is not None and listener is not None:
            try:
                listener(dict(info))
            except Exception as exc:
                try:
                    self._logger.warning("计算后端切换通知失败：%s", exc)
                except Exception:
                    pass
        return selected

    def backend_mode(self) -> str:
        with self._lock:
            return str(self._manager.mode)

    def active_backend(self) -> str:
        with self._lock:
            return str(self._manager.selected_backend_name())

    def is_cuda_available(self) -> bool:
        with self._lock:
            return bool(self._manager.gpu_available)

    def execute_job(self, operation: str, payload: Optional[Mapping[str, Any]] = None):
        """Run one CPU/CUDA backend job synchronously through the shared manager."""
        if self._closed:
            raise StalePluginInstanceError("计算服务已停用。")
        return self._manager.execute(ComputeJob(str(operation), dict(payload or {})))

    def health_check(self) -> bool:
        return (not self._closed) and (self._manager is not None) and (not self._executor._shutdown)

    # -- submit / cancel --------------------------------------------------

    def submit_task(
        self,
        fn,
        *,
        inputs,
        params,
        title="",
        owner_plugin_id,
        data_generation,
        timeout=60.0,
        heavy=False,
        on_finished=None,
    ) -> ComputeTaskHandle:
        if not callable(fn):
            raise TypeError("fn 必须是可调用对象。")
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "提交任务必须提供非空的 owner_plugin_id。")
        if isinstance(data_generation, bool) or not isinstance(data_generation, (int, np.integer)):
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "data_generation 必须是整数。")
        generation = int(data_generation)
        timeout_value: Optional[float]
        if timeout is None:
            timeout_value = None
        else:
            try:
                timeout_value = float(timeout)
            except (TypeError, ValueError, OverflowError):
                raise BandScopeError(ErrorCode.INVALID_PARAMS, "timeout 必须是正数秒数或 None。") from None
            if not math.isfinite(timeout_value) or timeout_value <= 0.0:
                raise BandScopeError(ErrorCode.INVALID_PARAMS, "timeout 必须是正数秒数或 None。")
        if inputs is None:
            inputs_dict: Dict[str, Any] = {}
        elif isinstance(inputs, Mapping):
            inputs_dict = dict(inputs)
        else:
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "inputs 必须是映射。")
        if params is None:
            params_dict: Dict[str, Any] = {}
        elif isinstance(params, Mapping):
            params_dict = dict(params)
        else:
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "params 必须是映射。")

        task_id = "compute-" + uuid.uuid4().hex[:12]
        handle = ComputeTaskHandle(
            self, task_id, fn=fn, inputs=inputs_dict, params=params_dict, title=title,
            owner_plugin_id=owner, data_generation=generation, timeout=timeout_value,
            heavy=bool(heavy), on_finished=on_finished,
        )
        with self._lock:
            self._check_admission(handle)
            versions = self._owner_versions(handle)
        # Budget traversal can call user-defined mappings. Do it outside the
        # scheduler lock, before registering anything that drain would await.
        rejection = None
        try:
            check_inputs_budget(inputs_dict, params_dict, self._budget)
        except ResourceLimitError as exc:
            rejection = exc

        stale = self._stale_error(handle)
        with self._lock:
            self._check_admission(handle)
            if versions != self._owner_versions(handle):
                raise StalePluginInstanceError("校验任务参数时参与插件已更换。")
            # Keep completed single-owner results readable after an orderly
            # wait-mode reload. A delegated result also belongs to its provider.
            handle._participant_versions = {
                pid: version for pid, version in versions.items() if pid != owner
            }
            self._tasks[task_id] = handle
            if rejection is None and stale is None:
                try:
                    # A queued work item owns only the ID, so cancelling it can
                    # free a large payload without waiting for a pool thread.
                    self._executor.submit(self._run_task, task_id)
                    return handle
                except RuntimeError as exc:
                    stale = StalePluginInstanceError(f"计算服务无法启动任务：{exc}")
                except BaseException:
                    self._tasks.pop(task_id, None)
                    raise
        if stale is not None:
            self._cancel_handle(handle, code=stale.code.value, message=stale.message)
        else:
            self._finalize(
                handle, TaskState.FAILED, error=rejection,
                error_code=ErrorCode.RESOURCE_LIMIT.value, error_message=rejection.message,
            )
        return handle

    def _owner_versions(self, handle: ComputeTaskHandle) -> Dict[str, int]:
        return {pid: self._sealed_versions.get(pid, 0) for pid in handle.involved_plugins}

    def _check_admission(self, handle: ComputeTaskHandle) -> None:
        if self._closed:
            raise StalePluginInstanceError("计算服务已停用，无法提交新任务。")
        sealed = self._sealed_owners.intersection(handle.involved_plugins)
        if sealed:
            raise StalePluginInstanceError(f"插件实例 {', '.join(sorted(sealed))} 已封口，不能继续提交任务。")
        paused = self._paused_owners.intersection(handle.involved_plugins)
        if paused:
            raise BandScopeError(
                ErrorCode.TASK_BUSY,
                f"插件 {', '.join(sorted(paused))} 正在等待版本切换，暂不接收新计算任务。",
            )

    def _instance_stale_locked(self, handle: ComputeTaskHandle) -> bool:
        return (
            self._closed or not self._sealed_owners.isdisjoint(handle.involved_plugins)
            or any(self._sealed_versions.get(pid, 0) != version
                   for pid, version in handle._participant_versions.items())
        )

    def _stale_error(self, handle: ComputeTaskHandle) -> Optional[BandScopeError]:
        # The generation checker and contribution handles may take locks in
        # other services. Never call either while holding our scheduler lock.
        with self._lock:
            if self._instance_stale_locked(handle):
                return StalePluginInstanceError("参与插件已停用，任务结果已丢弃。")
        if self._is_generation_stale(handle):
            return BandScopeError(ErrorCode.DATA_GENERATION_STALE, "数据代次已变化，任务结果已丢弃。")
        for contribution in handle._contributions:
            try:
                if contribution.is_valid():
                    continue
            except Exception:
                pass
            return StalePluginInstanceError("算法实例已失效，任务结果已丢弃。")
        return None

    def _run_task(self, task_id: str) -> None:
        with self._lock:
            handle = self._tasks.get(task_id)
            if handle is None or handle._state is not TaskState.QUEUED:
                return
            handle._in_worker = True
        acquired = False
        try:
            if handle.heavy:
                while not self._heavy_slots.acquire(timeout=0.02):
                    if handle.done():
                        return
                acquired = True
            stale = self._stale_error(handle)
            if stale is not None:
                self._cancel_handle(handle, code=stale.code.value, message=stale.message)
                return
            with self._lock:
                if handle._state is not TaskState.QUEUED:
                    return
                handle.started_at = self._clock()
                handle._state = TaskState.RUNNING
            handle._context.copy().run(self._execute, handle)
        except BaseException as exc:
            if is_cancellation_error(exc) or isinstance(exc, StalePluginInstanceError):
                code = ErrorCode.STALE_INSTANCE if isinstance(exc, StalePluginInstanceError) else ErrorCode.CANCELLED
                self._cancel_handle(handle, code=code.value, message=str(exc)[:500])
            else:
                self._finalize(
                    handle, TaskState.FAILED, error=exc,
                    error_code=_error_code_of(exc), error_message=str(exc)[:500],
                )
        finally:
            if acquired:
                self._heavy_slots.release()
            with self._lock:
                handle._in_worker = False
                self._retire_if_exited(handle)

    def _execute(self, handle: ComputeTaskHandle) -> None:
        def progress(fraction, message=""):
            self._report_progress(handle, fraction, message)

        handle.cancel_token.raise_if_cancelled()
        value = _invoke_fn(handle._fn, handle._inputs, handle._params, handle.cancel_token, progress)
        handle.cancel_token.raise_if_cancelled()
        validate_output_budget(value, self._budget)
        self._finalize(handle, TaskState.SUCCEEDED, value=value)

    def _retire_if_exited(self, handle: ComputeTaskHandle) -> None:
        """Called under the scheduler lock once either user callback or worker returns."""
        if handle._in_worker or handle._in_callback:
            return
        self._tasks.pop(handle.task_id, None)
        handle._inputs = {}
        handle._params = {}
        handle._fn = None
        handle._context = None
        handle._exited_event.set()

    def _report_progress(self, handle: ComputeTaskHandle, fraction, message="") -> None:
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            return
        if not math.isfinite(value):
            return
        value = min(1.0, max(0.0, value))
        with self._lock:
            if handle._state is not TaskState.RUNNING:
                return
            handle._progress_fraction = value
            handle._progress_message = str(message or "")[:300]

    def _cancel_handle(self, handle: ComputeTaskHandle, *, code: str, message: str) -> bool:
        return self._finalize(handle, TaskState.CANCELLED, error_code=code, error_message=message)

    def _expired(self, handle: ComputeTaskHandle) -> bool:
        return (
            handle.timeout is not None and handle.started_at is not None
            and self._clock() - handle.started_at >= handle.timeout
        )

    def _finalize(
        self,
        handle: ComputeTaskHandle,
        state: TaskState,
        *,
        error: Optional[BaseException] = None,
        error_code: str = "",
        error_message: str = "",
        value: Any = None,
    ) -> bool:
        if handle.done():
            return False
        stale = self._stale_error(handle) if state in (TaskState.SUCCEEDED, TaskState.FAILED) else None
        if error is not None:
            error = _detached_error(error)
        with self._lock:
            if handle._state in TERMINAL_STATES:
                return False
            # Recheck after arbitrary worker and output validation code, even
            # if it completed between two passes of the watchdog.
            if state in (TaskState.SUCCEEDED, TaskState.FAILED):
                if self._instance_stale_locked(handle):
                    stale = StalePluginInstanceError("参与插件已停用，迟到结果已丢弃。")
                elif handle.data_generation in self._invalidated_generations:
                    stale = BandScopeError(ErrorCode.DATA_GENERATION_STALE, "数据代次已变化，迟到结果已丢弃。")
                if stale is not None:
                    state = TaskState.CANCELLED
                    error_code, error_message = stale.code.value, stale.message
                elif handle.cancel_token.cancelled:
                    state = TaskState.CANCELLED
                    error_code, error_message = ErrorCode.CANCELLED.value, "任务已取消。"
                elif self._expired(handle):
                    state = TaskState.TIMEOUT
                    error_code = ErrorCode.TIMEOUT.value
                    error_message = f"任务超过时限 {handle.timeout:g} 秒，结果已丢弃。"
            if state in (TaskState.CANCELLED, TaskState.TIMEOUT):
                handle.cancel_token.cancel()
            handle._state = state
            handle.ended_at = self._clock()
            if state is TaskState.FAILED:
                handle._error_exception = error
            handle._error_code = error_code
            handle._error_message = error_message
            if state is TaskState.SUCCEEDED:
                handle._result_value = value
            callback, handle._on_finished = handle._on_finished, None
            handle._in_callback = callback is not None
            handle._done_event.set()
            if callback is None:
                self._retire_if_exited(handle)
                return True
        try:
            try:
                signature = inspect.signature(callback)
            except (TypeError, ValueError):
                signature = None
            if signature is None or any(
                parameter.kind in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                for parameter in signature.parameters.values()
            ):
                handle._context.run(callback, handle)
            else:
                handle._context.run(callback)
        except Exception as exc:  # callbacks must never break the scheduler
            try:
                self._logger.warning("计算任务完成回调抛出异常：%s", exc)
            except Exception:
                pass
        finally:
            with self._lock:
                handle._in_callback = False
                self._retire_if_exited(handle)
        return True

    def _result_or_raise(self, handle: ComputeTaskHandle) -> Any:
        with self._lock:
            state = handle._state
            code = handle._error_code
            message = handle._error_message
            error = handle._error_exception
            result = handle._result_value
        if state is TaskState.SUCCEEDED:
            stale = self._stale_error(handle)
            if stale is not None:
                self._discard_result(handle, code=stale.code.value, message=stale.message)
                raise stale
            return result
        if state is TaskState.CANCELLED:
            if code == ErrorCode.DATA_GENERATION_STALE.value:
                raise BandScopeError(ErrorCode.DATA_GENERATION_STALE, message or "数据代次已变化。")
            if code == ErrorCode.STALE_INSTANCE.value:
                raise StalePluginInstanceError(message or "插件实例已停用。")
            raise TaskCancelledError(message or "任务已取消。")
        if state is TaskState.TIMEOUT:
            raise TaskTimeoutError(message or "任务超时。")
        if state is TaskState.FAILED:
            if error is not None:
                # Raising the stored instance would capture the caller's frames.
                raise _detached_error(error)
            try:
                error_enum = ErrorCode(code or ErrorCode.OUTPUT_VALIDATION_FAILED.value)
            except ValueError:
                error_enum = ErrorCode.OUTPUT_VALIDATION_FAILED
            raise BandScopeError(error_enum, message or "任务失败。")
        raise BandScopeError(ErrorCode.INVALID_PARAMS, f"任务尚未结束：{state.value}")

    def _discard_result(self, handle: ComputeTaskHandle, *, code: str, message: str) -> None:
        with self._lock:
            handle._state = TaskState.CANCELLED
            handle._error_code = str(code)
            handle._error_message = str(message)
            handle._error_exception = None
            handle._result_value = None
            handle.cancel_token.cancel()

    # -- generation / owner / shutdown guards -----------------------------

    def _is_generation_stale(self, handle: ComputeTaskHandle) -> bool:
        generation = handle.data_generation
        checker = self._generation_checker
        # The submitting business service rechecks the bound page and revision
        # before committing. Explicit invalidation and participant checks stay active.
        if checker is not None and handle._sourceless_page_id is None:
            try:
                if not checker(generation):
                    return True
            except Exception:
                return True
        return generation in self._invalidated_generations

    def invalidate_generation(self, generation: int) -> None:
        try:
            value = int(generation)
        except (TypeError, ValueError):
            return
        with self._lock:
            self._invalidated_generations.add(value)
            targets = [h for h in self._tasks.values() if h.data_generation == value]
        for handle in targets:
            self._cancel_handle(
                handle,
                code=ErrorCode.DATA_GENERATION_STALE.value,
                message="数据代次已变化，任务被取消，迟到结果已丢弃。",
            )

    def seal_owner(self, owner_plugin_id: str) -> None:
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return
        with self._lock:
            self._sealed_owners.add(owner)
            self._sealed_versions[owner] = self._sealed_versions.get(owner, 0) + 1
            targets = [h for h in self._tasks.values() if owner in h.involved_plugins]
        for handle in targets:
            self._cancel_handle(
                handle,
                code=ErrorCode.STALE_INSTANCE.value,
                message="插件实例已停用，任务被取消，迟到结果已丢弃。",
            )

    def unseal_owner(self, owner_plugin_id: str) -> None:
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return
        with self._lock:
            self._sealed_owners.discard(owner)

    def pause_owner(self, owner_plugin_id: str) -> None:
        """暂停接收涉及该插件的新任务，不中断已在运行中的旧任务。"""
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return
        with self._lock:
            self._paused_owners.add(owner)

    def resume_owner(self, owner_plugin_id: str) -> None:
        """恢复接收涉及该插件的新任务。"""
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return
        with self._lock:
            self._paused_owners.discard(owner)

    def active_tasks_for_owner(self, owner_plugin_id: str) -> Tuple[Dict[str, Any], ...]:
        """列出仍在运行或尚未实际退出的后台任务摘要（含通过 involved_plugins 关联的任务）。"""
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return ()
        with self._lock:
            return tuple(
                {
                    "task_id": h.task_id,
                    "title": h.title,
                    "owner_plugin_id": h.owner_plugin_id,
                    "state": h.state().value,
                    "involved_plugins": list(h.involved_plugins),
                }
                for h in self._tasks.values() if owner in h.involved_plugins
            )

    def wait_for_owner_exit(
        self,
        owner_plugin_id: str,
        *,
        timeout: float = 5.0,
        cancel: bool = False,
    ) -> bool:
        """等待涉及该插件的后台函数真正退出线程。

        ``cancel=False`` 时等待旧版本任务正常算完并提交结果；
        ``cancel=True`` 时发送协作取消并作废结果，但仍必须等待底层函数退出。
        超时未退出返回 False（绝不强杀或强卸载）。
        """
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return True
        self.pause_owner(owner)
        with self._lock:
            targets = [h for h in self._tasks.values() if owner in h.involved_plugins]
        if cancel:
            for handle in targets:
                self._cancel_handle(
                    handle,
                    code=ErrorCode.CANCELLED.value,
                    message=f"因更新或停用插件 {owner}，任务已取消。",
                )
        deadline = time.monotonic() + max(0.0, float(timeout))
        for handle in targets:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                if not handle._exited_event.is_set():
                    return False
                continue
            if not handle._exited_event.wait(timeout=remaining):
                return False
        return True

    def _watchdog_loop(self) -> None:
        while not self._stop_event.wait(0.02):
            try:
                self._watchdog_pass()
            except Exception:
                pass

    def _watchdog_pass(self) -> None:
        with self._lock:
            active = [h for h in self._tasks.values() if h._state not in TERMINAL_STATES]
        for handle in active:
            stale = self._stale_error(handle)
            if stale is not None:
                self._cancel_handle(handle, code=stale.code.value, message=stale.message)
            elif handle.cancel_token.cancelled:
                self._cancel_handle(handle, code=ErrorCode.CANCELLED.value, message="任务已取消。")
            elif self._expired(handle):
                self._finalize(
                    handle, TaskState.TIMEOUT,
                    error_code=ErrorCode.TIMEOUT.value,
                    error_message=f"任务超过时限 {handle.timeout:g} 秒，结果已丢弃。",
                )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            targets = list(self._tasks.values())
        for handle in targets:
            self._cancel_handle(
                handle,
                code=ErrorCode.STALE_INSTANCE.value,
                message="计算服务已停用，任务被取消，迟到结果已丢弃。",
            )
        self._stop_event.set()
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            self._executor.shutdown(wait=False)
        if self._watchdog.is_alive() and threading.current_thread() is not self._watchdog:
            self._watchdog.join(timeout=1.0)
