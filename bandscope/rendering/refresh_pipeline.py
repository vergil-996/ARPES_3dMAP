from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, auto
import time
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from PyQt5.QtCore import QObject, QRunnable, QThreadPool, QTimer, pyqtSignal, pyqtSlot


class RenderQuality(Enum):
    PREVIEW = "preview"
    EXACT = "exact"


class RefreshCause(Enum):
    DATA_SOURCE = auto()
    DATA_SCOPE = auto()
    DENOISE = auto()
    ANALYSIS = auto()
    ROTATION = auto()
    TRANSFER_FUNCTION = auto()
    DISPLAY_MAPPING = auto()
    GEOMETRY = auto()
    OVERLAY = auto()
    PAGE_ACTIVATION = auto()


@dataclass(frozen=True)
class RefreshTarget:
    """一次刷新指向的目标：页面 +（可选）视图 +（可选）数据源。

    纯数据对象，脱离主窗口即可单测。宿主用 _active_refresh_target() 给出
    「此刻谁有效」，请求拿自己的 target 去匹配：页面必配；请求带 source_id
    时必须与当前源一致；请求带 view_id 时必须与当前活动视图一致——当前已经没有
    活动视图（view_id is None）时，带具体视图的视觉请求一律不匹配。
    """

    page_id: str
    view_id: Optional[str] = None
    source_id: Optional[str] = None

    def matches(self, current: Optional["RefreshTarget"]) -> bool:
        if current is None:
            return False
        if str(self.page_id) != str(current.page_id):
            return False
        if self.source_id is not None and str(self.source_id) != str(current.source_id):
            return False
        if self.view_id is not None:
            if current.view_id is None or str(self.view_id) != str(current.view_id):
                return False
        return True


@dataclass(frozen=True)
class RefreshRequest:
    generation: int
    page_id: str
    cause: RefreshCause
    quality: RenderQuality
    snapshot: Mapping[str, Any] = field(default_factory=dict)
    #: 发起时所在的视图 / 数据源；不给表示这一路不按视图 / 源判定（去噪等合成页）。
    view_id: Optional[str] = None
    source_id: Optional[str] = None

    @property
    def target(self) -> RefreshTarget:
        return RefreshTarget(
            page_id=self.page_id, view_id=self.view_id, source_id=self.source_id
        )


@dataclass(frozen=True)
class ComputeJob:
    operation: str
    payload: Mapping[str, Any]


@dataclass
class ComputeResult:
    value: Any
    backend: str = "CPU"
    metadata: Dict[str, Any] = field(default_factory=dict)


class _WorkerSignals(QObject):
    finished = pyqtSignal(object, object)
    failed = pyqtSignal(object, object)


class _ComputeTask(QRunnable):
    def __init__(self, request: RefreshRequest, work: Callable[[], ComputeResult]):
        super().__init__()
        self.request = request
        self.work = work
        self.signals = _WorkerSignals()

    @pyqtSlot()
    def run(self):
        try:
            result = self.work()
        except Exception as exc:  # pragma: no cover - exercised through the signal path
            self.signals.failed.emit(self.request, exc)
            return
        self.signals.finished.emit(self.request, result)


class RefreshCoordinator(QObject):
    """Coalesce UI refreshes and run at most one numerical job at a time.

    VTK/Qt rendering is deliberately not performed here.  The coordinator only
    emits requests/results back to the GUI thread. During rotation or an opted-in continuous drag,
    a completed preview can be presented after newer input arrives; a newer presented
    frame, another interaction, or an exact dispatch still makes it obsolete.
    """

    dispatch_requested = pyqtSignal(object)
    result_ready = pyqtSignal(object, object)
    failed = pyqtSignal(object, str)
    status_changed = pyqtSignal(str, str)

    def __init__(self, parent=None, *, preview_interval_ms=66, exact_idle_ms=180):
        super().__init__(parent)
        self.preview_interval_ms = int(preview_interval_ms)
        self.exact_idle_ms = int(exact_idle_ms)
        self._generation = 0
        self._latest_generation: Dict[str, int] = {}
        self._latest_cause: Dict[str, RefreshCause] = {}
        self._pending_preview: Optional[RefreshRequest] = None
        self._pending_exact: Optional[RefreshRequest] = None
        self._running: Optional[Tuple[RefreshRequest, _ComputeTask]] = None
        self._pending_compute: Optional[Tuple[RefreshRequest, Callable[[], ComputeResult]]] = None
        self._last_preview_started_at = None
        self._presented_generation: Dict[str, int] = {}
        self._latest_exact_dispatch: Dict[str, int] = {}
        #: 被按视图 / 按源作废的在途请求代数：完成时既不呈递也不报失败。
        self._cancelled_generations: set = set()

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._dispatch_preview)

        self._exact_timer = QTimer(self)
        self._exact_timer.setSingleShot(True)
        self._exact_timer.timeout.connect(self._dispatch_exact)

        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)

    def make_request(self, page_id, cause, quality, snapshot=None, *, view_id=None, source_id=None):
        self._generation += 1
        return self._make_request_with_generation(
            self._generation, page_id, cause, quality, snapshot, view_id, source_id
        )

    def make_quality_pair(self, page_id, cause, snapshot=None, *, view_id=None, source_id=None):
        """Create PREVIEW/EXACT requests for one logical UI interaction."""
        self._generation += 1
        generation = self._generation
        preview = self._make_request_with_generation(
            generation, page_id, cause, RenderQuality.PREVIEW, snapshot, view_id, source_id
        )
        exact = self._make_request_with_generation(
            generation, page_id, cause, RenderQuality.EXACT, snapshot, view_id, source_id
        )
        return preview, exact

    def _make_request_with_generation(
        self, generation, page_id, cause, quality, snapshot, view_id=None, source_id=None
    ):
        request = RefreshRequest(
            generation=int(generation),
            page_id=str(page_id or "home"),
            cause=cause,
            quality=quality,
            snapshot=dict(snapshot or {}),
            view_id=None if view_id is None else str(view_id),
            source_id=None if source_id is None else str(source_id),
        )
        self._latest_generation[request.page_id] = request.generation
        self._latest_cause[request.page_id] = request.cause
        return request

    def schedule_interactive(
        self,
        preview_request,
        exact_request,
        *,
        preview_interval_ms=None,
    ):
        if preview_request.generation != exact_request.generation:
            raise ValueError("Interactive preview and exact requests must share a generation.")
        self._latest_generation[preview_request.page_id] = preview_request.generation
        self._latest_cause[preview_request.page_id] = preview_request.cause
        self._pending_preview = preview_request
        self._pending_exact = exact_request
        if not self._preview_timer.isActive():
            interval = (
                self.preview_interval_ms
                if preview_interval_ms is None
                else int(preview_interval_ms)
            )
            self._preview_timer.start(self._preview_delay(interval))
        self._exact_timer.start(self.exact_idle_ms)
        self.status_changed.emit("preview", "")

    def schedule_preview(self, request: RefreshRequest, *, preview_interval_ms=None):
        self._latest_generation[request.page_id] = request.generation
        self._latest_cause[request.page_id] = request.cause
        self._pending_preview = request
        if not self._preview_timer.isActive():
            # Rotation events are already coalesced by the dial scheduler.
            interval = self.preview_interval_ms if preview_interval_ms is None else int(preview_interval_ms)
            if request.cause == RefreshCause.ROTATION:
                interval = 0
            self._preview_timer.start(self._preview_delay(interval))
        self.status_changed.emit("preview", "")

    def schedule_exact(self, request: RefreshRequest, *, immediate=False):
        self._latest_generation[request.page_id] = request.generation
        self._latest_cause[request.page_id] = request.cause
        self._pending_exact = request
        self.status_changed.emit("computing", "")
        if immediate:
            self._cancel_pending_preview(request.page_id)
            self._exact_timer.stop()
            self._dispatch_exact()
        else:
            self._exact_timer.start(self.exact_idle_ms)

    def dispatch_now(self, request: RefreshRequest):
        self._latest_generation[request.page_id] = request.generation
        self._latest_cause[request.page_id] = request.cause
        self.dispatch_requested.emit(request)

    def submit_compute(self, request: RefreshRequest, work: Callable[[], ComputeResult]):
        self._latest_generation[request.page_id] = request.generation
        self._latest_cause[request.page_id] = request.cause
        if self._running is not None:
            self._pending_compute = (request, work)
            return
        self._start_compute(request, work)

    def cancel_page(self, page_id):
        page_id = str(page_id)
        self._latest_generation[page_id] = self._generation + 1
        self._latest_cause.pop(page_id, None)
        self._latest_exact_dispatch[page_id] = max(
            self._latest_exact_dispatch.get(page_id, 0), self._generation
        )
        if self._pending_preview is not None and self._pending_preview.page_id == page_id:
            self._pending_preview = None
        if self._pending_exact is not None and self._pending_exact.page_id == page_id:
            self._pending_exact = None
        if self._pending_compute is not None and self._pending_compute[0].page_id == page_id:
            self._pending_compute = None

    def cancel_view(self, view_id):
        """视图关闭 / 换主：作废这个视图的待派发槽位与在途请求。

        不带 view_id 的请求（去噪等合成页）不属于任何视图，不受影响。
        """
        view_id = str(view_id)
        return self._cancel_requests(
            lambda request: request.view_id is not None and str(request.view_id) == view_id
        )

    def cancel_source(self, source_id):
        """切源 / 同源替换 core：作废旧源的待派发槽位与在途请求。"""
        source_id = str(source_id)
        return self._cancel_requests(
            lambda request: request.source_id is not None and str(request.source_id) == source_id
        )

    def _cancel_requests(self, matches) -> int:
        """按谓词清掉待派发槽位并作废在途请求；返回被作废的页面数。

        在途请求的代数记进 _cancelled_generations：完成时既不呈递、不报失败，
        也不发 status_changed("complete")；对应页的代数同时抬到当前计数之上，
        旋转晚到预览一并失去资格（_latest_cause 被清掉）。
        """
        pages = set()
        for slot in ("_pending_preview", "_pending_exact"):
            request = getattr(self, slot)
            if request is not None and matches(request):
                setattr(self, slot, None)
                pages.add(str(request.page_id))
        pending_compute = self._pending_compute
        if pending_compute is not None and matches(pending_compute[0]):
            self._pending_compute = None
            pages.add(str(pending_compute[0].page_id))
        running = self._running[0] if self._running is not None else None
        if running is not None and matches(running):
            self._cancelled_generations.add(int(running.generation))
            pages.add(str(running.page_id))
        for page_id in pages:
            self._latest_generation[page_id] = self._generation + 1
            self._latest_cause.pop(page_id, None)
        return len(pages)

    def is_current(self, request: RefreshRequest):
        if int(getattr(request, "generation", -1)) in self._cancelled_generations:
            return False
        return self._latest_generation.get(request.page_id) == request.generation

    def has_active_work(self) -> bool:
        """是否存在在途后台计算或待派发的刷新请求。"""
        return bool(
            self._running is not None
            or self._pending_compute is not None
            or self._pending_exact is not None
            or self._pending_preview is not None
        )

    def finish_sync_dispatch(
        self, request: RefreshRequest, status: str = "complete", backend: str = ""
    ) -> bool:
        """同步派发结束时收尾状态（仅在无在途/待派发工作且请求仍有效时发射）。"""
        if self.has_active_work() or not self.is_current(request):
            return False
        self.status_changed.emit(str(status or "complete"), str(backend or ""))
        return True

    def mark_presented(self, request: RefreshRequest):
        """Include cache-hit frames that do not pass through the worker queue."""
        generation = getattr(request, "generation", None)
        if generation is None:
            return
        page_id = str(request.page_id)
        self._presented_generation[page_id] = max(
            generation, self._presented_generation.get(page_id, 0)
        )

    def shutdown(self, wait_ms=2000):
        self._preview_timer.stop()
        self._exact_timer.stop()
        self._pending_preview = None
        self._pending_exact = None
        self._pending_compute = None
        self._cancelled_generations.clear()
        self._pool.waitForDone(int(wait_ms))

    def _preview_delay(self, interval):
        if self._last_preview_started_at is None:
            return int(interval)
        elapsed_ms = (time.monotonic() - self._last_preview_started_at) * 1000.0
        return max(0, int(round(interval - elapsed_ms)))

    def _cancel_pending_preview(self, page_id):
        if self._pending_preview is not None and self._pending_preview.page_id == page_id:
            self._pending_preview = None
        if self._pending_preview is None:
            self._preview_timer.stop()

    def _dispatch_preview(self):
        request = self._pending_preview
        self._pending_preview = None
        if request is not None and self.is_current(request):
            self._last_preview_started_at = time.monotonic()
            self.dispatch_requested.emit(request)

    def _dispatch_exact(self):
        request = self._pending_exact
        self._pending_exact = None
        if request is not None and self.is_current(request):
            self._cancel_pending_preview(request.page_id)
            page_id = str(request.page_id)
            self._latest_exact_dispatch[page_id] = max(
                request.generation, self._latest_exact_dispatch.get(page_id, 0)
            )
            self.dispatch_requested.emit(request)

    def _start_compute(self, request, work):
        task = _ComputeTask(request, work)
        task.signals.finished.connect(self._on_compute_finished)
        task.signals.failed.connect(self._on_compute_failed)
        self._running = (request, task)
        self.status_changed.emit("computing", "")
        self._pool.start(task)

    @pyqtSlot(object, object)
    def _on_compute_finished(self, request, result):
        self._running = None
        # 先按「是否被作废」判定，再清账：作废的请求既不呈递也不报完成。
        cancelled = int(getattr(request, "generation", -1)) in self._cancelled_generations
        is_current = (not cancelled) and self.is_current(request)
        page_id = str(request.page_id)
        present_late_preview = bool(
            not is_current
            and not cancelled
            and request.quality == RenderQuality.PREVIEW
            and (request.cause == RefreshCause.ROTATION or request.snapshot.get("progressive_preview"))
            and self._latest_cause.get(page_id) == request.cause
            and request.generation > self._presented_generation.get(page_id, 0)
            and request.generation > self._latest_exact_dispatch.get(page_id, 0)
        )
        self._cancelled_generations.discard(int(getattr(request, "generation", -1)))
        if is_current or present_late_preview:
            self.result_ready.emit(request, result)
            self.mark_presented(request)
            if is_current:
                self.status_changed.emit("complete", getattr(result, "backend", ""))
        self._start_pending_compute()

    @pyqtSlot(object, object)
    def _on_compute_failed(self, request, exc):
        self._running = None
        cancelled = int(getattr(request, "generation", -1)) in self._cancelled_generations
        is_current = (not cancelled) and self.is_current(request)
        self._cancelled_generations.discard(int(getattr(request, "generation", -1)))
        if is_current:
            self.failed.emit(request, str(exc))
        self._start_pending_compute()

    def _start_pending_compute(self):
        pending = self._pending_compute
        self._pending_compute = None
        if pending is None:
            return
        request, work = pending
        if self.is_current(request):
            self._start_compute(request, work)
