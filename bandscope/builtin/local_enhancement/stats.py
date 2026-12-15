# -*- coding: utf-8 -*-
"""局部增强的异步统计缓存。

统计（背景区域外样本范围、区域范围）通过公开的 IComputeService.submit_task 提交，
工作线程完成回调在主线程刷新；页面失效/区域移动后旧代次结果一律丢弃。

"""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, Optional, Tuple

from bandscope.contracts.compute import TaskState
from bandscope.processing.local_enhancement import finite_range

from .state import PLUGIN_ID


def _style_signature(style):
    if not isinstance(style, dict):
        return repr(style)
    return repr(sorted((str(k), repr(v)) for k, v in style.items()))


class EnhancementStatsCache:
    """按 (page_id, 请求键) 缓存的异步统计；代次令牌保证迟到结果被丢弃。"""

    def __init__(self, *, on_ready: Optional[Callable[..., None]] = None, logger: Any = None):
        self._lock = threading.RLock()
        self._entries: Dict[tuple, Any] = {}
        self._pending: Dict[tuple, Tuple[int, int]] = {}
        self._failed: set = set()
        self._tokens: Dict[str, int] = {}
        self._sequence = 0
        self._closed = False
        self._on_ready = on_ready
        self._logger = logger
        self._handles: Dict[tuple, Any] = {}

    @property
    def closed(self) -> bool:
        return self._closed

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._failed.clear()
            self._pending.clear()
            self._handles.clear()

    def invalidate(self, page_id: Optional[str] = None) -> None:
        """使某页（或全部页）的缓存与在途统计失效。"""
        with self._lock:
            if page_id is None:
                for key in list(self._tokens):
                    self._tokens[key] = self._tokens.get(key, 0) + 1
                self._entries.clear()
                self._failed.clear()
                self._pending.clear()
                self._handles.clear()
                return
            pid = str(page_id)
            self._tokens[pid] = self._tokens.get(pid, 0) + 1
            for key in [k for k in self._entries if k and k[0] == pid]:
                self._entries.pop(key, None)
            for key in [k for k in self._failed if k and k[0] == pid]:
                self._failed.discard(key)
            for key in [k for k in self._pending if k and k[0] == pid]:
                token_job = self._pending.pop(key, None)
                handle = self._handles.pop(key, None)
                if handle is not None and token_job is not None:
                    try:
                        handle.cancel()
                    except Exception:
                        pass

    def peek(self, page_id: str, key: tuple) -> Tuple[bool, Any]:
        full = (str(page_id),) + tuple(key)
        with self._lock:
            if full in self._entries:
                return True, self._entries[full]
        return False, None

    def pending(self, page_id: str, key: tuple) -> bool:
        full = (str(page_id),) + tuple(key)
        with self._lock:
            return full in self._pending

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def request(
        self,
        compute_service: Any,
        *,
        page_id: str,
        data_generation: int,
        key: tuple,
        values: Any,
        style: Any = None,
        include_zero: bool = False,
        runner: Optional[Callable[..., Any]] = None,
    ) -> Tuple[bool, Any]:
        """返回 (hit, value)；未命中时提交一次异步任务并返回 (False, None)。"""
        pid = str(page_id)
        full = (pid,) + tuple(key)
        with self._lock:
            if self._closed:
                return False, None
            if full in self._entries:
                return True, self._entries[full]
            if full in self._pending or full in self._failed:
                return False, None
            token = self._tokens.get(pid, 0)
            self._sequence += 1
            job = self._sequence
            self._pending[full] = (token, job)
        compute_value = runner if runner is not None else None

        def task(values_in, params, cancel, progress):
            if compute_value is not None:
                return compute_value(values_in, params, cancel, progress)
            return finite_range(
                values_in["values"],
                params.get("style"),
                include_zero=bool(params.get("include_zero")),
            )

        def finished(handle):
            self._complete(full, pid, token, job, handle)

        if compute_service is None:
            try:
                result = finite_range(values, style, include_zero=bool(include_zero))
            except Exception:
                with self._lock:
                    self._pending.pop(full, None)
                    self._failed.add(full)
                return False, None
            with self._lock:
                self._pending.pop(full, None)
                if not self._closed and self._tokens.get(pid, 0) == token:
                    self._entries[full] = result
                    ready = True
                else:
                    ready = False
            if ready and callable(self._on_ready):
                self._on_ready(pid, full, result)
            return True, result
        try:
            handle = compute_service.submit_task(
                task,
                inputs={"values": values},
                params={"style": style, "include_zero": bool(include_zero)},
                title="局部增强统计",
                owner_plugin_id=PLUGIN_ID,
                data_generation=int(data_generation),
                timeout=30.0,
                on_finished=finished,
            )
        except Exception:
            with self._lock:
                self._pending.pop(full, None)
                self._failed.add(full)
            return False, None
        with self._lock:
            if full in self._pending and self._pending[full] == (token, job):
                self._handles[full] = handle
            else:
                try:
                    handle.cancel()
                except Exception:
                    pass
        return False, None

    def _complete(self, full, page_id, token, job, handle) -> None:
        with self._lock:
            current = self._pending.get(full)
            if current is not None and current[1] == job:
                self._pending.pop(full, None)
            self._handles.pop(full, None)
            if self._closed:
                return
            if self._tokens.get(page_id, 0) != token:
                # 页面/区域已变化：丢弃迟到结果，不写缓存也不通知。
                return
            if current is not None and current[1] != job:
                return
        try:
            state_value = handle.state()
            if state_value is not TaskState.SUCCEEDED:
                with self._lock:
                    self._failed.add(full)
                return
            result = handle.result(timeout=2.0)
        except Exception:
            with self._lock:
                self._failed.add(full)
            return
        with self._lock:
            if self._closed or self._tokens.get(page_id, 0) != token:
                return
            self._entries[full] = result
        if callable(self._on_ready):
            try:
                self._on_ready(page_id, full, result)
            except Exception:
                if self._logger is not None:
                    try:
                        self._logger.exception("局部增强统计完成回调失败")
                    except Exception:
                        pass

    def cancel_all(self) -> None:
        with self._lock:
            self._closed = True
            handles = list(self._handles.values())
            self._handles.clear()
            self._pending.clear()
        for handle in handles:
            try:
                handle.cancel()
            except Exception:
                pass
