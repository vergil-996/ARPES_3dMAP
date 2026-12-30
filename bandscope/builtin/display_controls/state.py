# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 的共享状态层（纯模型，零 Qt/VTK 导入）。

持有每个页面/视图的显示样式、色带名称、相机姿态、旋转请求代次与区间缓存。
界面控件通过插件本地扩展服务取得同一份状态；状态变化通过监听器与自身命名空间
事件（``builtin.display_controls.*``）广播，停用后立即封口并清空全部缓存。
"""
from __future__ import annotations

import copy
import math
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.builtin.display_controls.colormaps import ColormapCatalog
from bandscope.contracts.errors import StalePluginInstanceError
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_COLORMAPS,
    EXT_PAGE_TYPES,
)
from bandscope.core.axis_interval import AxisInterval, AxisSpace, nearest_index
from bandscope.core.display_target import DisplayTarget
from bandscope.core.drawing_ratio import DrawingRatio, rotation_allowed
from bandscope.core.camera_pose import (
    DEFAULT_AZIMUTH,
    DEFAULT_ELEVATION,
    DEFAULT_ROLL,
    MAX_DISTANCE,
    MIN_DISTANCE,
    clamp_elevation,
    wrap_signed_degrees,
)
from bandscope.core.display_style import (
    DISPLAY_SMOOTHING_KEY,
    INDEPENDENT_MODE,
    SMOOTHING_OFF,
    new_display_style,
    next_display_smoothing,
    normalize_display_smoothing,
    normalize_opacity_points,
    resolved_display_style,
    with_display_mode,
)
from bandscope.core.opacity_curve import (
    OPACITY_LINEAR,
    normalize_opacity_interpolation,
)
from bandscope.processing.local_enhancement import cumulative_histogram

#: 默认输出色带名称（与 ``bandscope.rendering.color_mapping`` 保持一致）。
DEFAULT_COLORMAP = "magma"

#: 旋转盘连续拖动的预览合并间隔（与 1.x RefreshCoordinator 预览间隔一致）。
ROTATION_PREVIEW_INTERVAL_MS = 16

#: 只影响显示映射、不改变直方图数据的页面参数键。
_DISPLAY_ONLY_PARAMS = frozenset(
    {
        "display_style",
        "colormap",
        "colormap_range",
        "camera_pose",
        "camera",
        "local_enhancement",
        "show_3d_axes",
        "render_quality",
    }
)

#: 决定直方图数据内容的快照元数据键（不含 display_style / colormap 等显示映射）。
_HISTOGRAM_METADATA_KEYS: Tuple[str, ...] = (
    "aggregation",
    "frame_index",
    "time_range",
    "time_interval",
    "slice",
    "crop_bounds",
    "axes_roles",
    "source_shape",
    "e_flipped",
    "z_rotated",
    "rotation_deg",
    "denoise",
    "applied_ops",
    "applied_transforms",
    "axis_interval",
)

#: 局部增强选区变化时广播当前调整对象的显示样式（契约外插件间事件协作）。
EXTERNAL_STYLE_SYNC_TOPIC = "builtin.local_enhancement.display_style_sync"

#: 外部显示目标接受写入的样式键（色带名仍走页面级 colormap 参数）。
EXTERNAL_TARGET_WRITABLE: Tuple[str, ...] = (
    "levels",
    "colormap_range",
    "intensity_map",
)

#: 默认等轴 3D 视角常量（来自 ``bandscope.core.camera_pose``）。
DEFAULT_CAMERA_AZIMUTH = DEFAULT_AZIMUTH
DEFAULT_CAMERA_ELEVATION = DEFAULT_ELEVATION
DEFAULT_CAMERA_ROLL = DEFAULT_ROLL
DEFAULT_CAMERA_DISTANCE = 300.0

MIN_CAMERA_DISTANCE = MIN_DISTANCE
MAX_CAMERA_DISTANCE = MAX_DISTANCE

#: 1.x 相机视角预设角度（方位角、仰角、滚转）；XY 取 89.999° 避开极点退化。
CAMERA_PRESET_ANGLES: Dict[str, Tuple[float, float, float]] = {
    "3d": (DEFAULT_AZIMUTH, DEFAULT_ELEVATION, DEFAULT_ROLL),
    "xy": (0.0, 89.999, 0.0),
    "xz": (0.0, 0.0, 0.0),
    "yz": (90.0, 0.0, 0.0),
}

_CAMERA_FIELDS: Tuple[str, ...] = ("azimuth", "elevation", "roll", "distance")

Listener = Callable[[str, Dict[str, Any]], None]


def _finite(value: Any, default: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    if not math.isfinite(result):
        return float(default)
    return result


def _wrap_signed_degrees(value: Any) -> float:
    return wrap_signed_degrees(_finite(value, 0.0))


def _clamp_elevation(value: Any) -> float:
    return clamp_elevation(_finite(value, 0.0))


def _clamp_distance(value: Any) -> float:
    return max(MIN_CAMERA_DISTANCE, min(MAX_CAMERA_DISTANCE, _finite(value, DEFAULT_CAMERA_DISTANCE)))


def _normalize_angle(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("旋转角度必须是有限数值。") from exc
    if not math.isfinite(number):
        raise ValueError("旋转角度必须是有限数值。")
    return max(-360.0, min(360.0, round(number, 2)))


@dataclass(frozen=True)
class ExternalDisplayTarget:
    """非页型目标（局部增强的区域 / 共同样式 / 全部显示）的显示样式快照。

    - ``kind``：``region`` / ``common`` / ``show_all``；
    - ``target_id``：区域 id（``show_all`` 为空）；
    - ``style`` / ``colormap``：卡片回显样式；
    - ``editable``：当前是否允许编辑。
    """

    kind: str
    target_id: Optional[str] = None
    style: Mapping[str, Any] = field(default_factory=dict)
    colormap: str = DEFAULT_COLORMAP
    editable: bool = True

    def descriptor(self) -> Tuple[str, Optional[str]]:
        return (self.kind, self.target_id)


@dataclass(frozen=True)
class RotationRequest:
    """一次精确旋转计算请求的令牌：只有最新代次、最新请求的结果可以落地。"""

    token: int
    epoch: int
    angle: float


class RotationController:
    """实时旋转预览与精确结果落地守卫。

    - ``preview(angle)``：拖动中立即更新目标角度，同时推进代次，使所有在途结果失效；
    - ``commit(angle)``：松手/输入提交，落定角度并推进代次；
    - ``issue_request()``：为当前代次签发精确计算请求；
    - ``accept_result(request, angle=None)``：仅接受当前代次、最新请求且角度吻合的结果，
      旧结果返回 ``False`` 并被计数，绝不覆盖新状态。
    """

    def __init__(self, view_id: str = "") -> None:
        self.view_id = str(view_id or "")
        self._angle = 0.0
        self._previewing = False
        self._epoch = 0
        self._next_token = 0
        self._latest_token = 0
        self._latest_token_epoch = -1
        self._applied_angle = 0.0
        self._applied_revision = 0
        self._stale_ignored = 0

    @property
    def angle(self) -> float:
        return self._angle

    @property
    def previewing(self) -> bool:
        return self._previewing

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def applied_angle(self) -> float:
        return self._applied_angle

    @property
    def applied_revision(self) -> int:
        return self._applied_revision

    @property
    def stale_ignored(self) -> int:
        return self._stale_ignored

    def preview(self, angle: Any) -> float:
        value = _normalize_angle(angle)
        if not self._previewing or value != self._angle:
            self._epoch += 1
        self._previewing = True
        self._angle = value
        return value

    def commit(self, angle: Any) -> float:
        value = _normalize_angle(angle)
        self._epoch += 1
        self._angle = value
        self._previewing = False
        return value

    def issue_request(self, angle: Optional[Any] = None) -> RotationRequest:
        target = self._angle if angle is None else _normalize_angle(angle)
        self._next_token += 1
        token = self._next_token
        self._latest_token = token
        self._latest_token_epoch = self._epoch
        return RotationRequest(token=token, epoch=self._epoch, angle=target)

    def accept_result(self, request: RotationRequest, angle: Optional[Any] = None) -> bool:
        if not isinstance(request, RotationRequest):
            self._stale_ignored += 1
            return False
        if request.epoch != self._epoch or request.token != self._latest_token:
            self._stale_ignored += 1
            return False
        if request.token != self._latest_token or request.epoch != self._latest_token_epoch:
            self._stale_ignored += 1
            return False
        actual = request.angle if angle is None else _finite(angle, float("nan"))
        if not math.isfinite(actual) or abs(actual - request.angle) > 1e-6:
            self._stale_ignored += 1
            return False
        if abs(request.angle - self._angle) > 1e-6:
            self._stale_ignored += 1
            return False
        self._applied_angle = self._angle
        self._applied_revision += 1
        return True


def default_camera_pose() -> Dict[str, float]:
    return {
        "azimuth": DEFAULT_CAMERA_AZIMUTH,
        "elevation": DEFAULT_CAMERA_ELEVATION,
        "roll": DEFAULT_CAMERA_ROLL,
        "distance": DEFAULT_CAMERA_DISTANCE,
    }


def normalize_camera_pose(pose: Any, *, base: Optional[Mapping[str, Any]] = None, field: Optional[str] = None) -> Dict[str, float]:
    """规范化相机姿态；``field`` 给定且命中时只采用该字段，其余保持 ``base`` 精确值。"""

    current = default_camera_pose()
    if isinstance(base, Mapping):
        for key in _CAMERA_FIELDS:
            if key in base:
                current[key] = float(base[key])
    if pose is None:
        return current
    if isinstance(pose, Mapping):
        incoming = {key: pose.get(key) for key in _CAMERA_FIELDS if key in pose}
    else:
        incoming = {key: getattr(pose, key, None) for key in _CAMERA_FIELDS if hasattr(pose, key)}
    if field in _CAMERA_FIELDS:
        if field not in incoming:
            return current
        incoming = {field: incoming[field]}
    merged = dict(current)
    merged.update({key: value for key, value in incoming.items() if value is not None})
    return {
        "azimuth": _wrap_signed_degrees(merged.get("azimuth")),
        "elevation": _clamp_elevation(merged.get("elevation")),
        "roll": _wrap_signed_degrees(merged.get("roll")),
        "distance": _clamp_distance(merged.get("distance")),
    }


class DisplayControlsService:
    """显示控制插件的共享状态服务（注册为 ``builtin.display_controls.state``）。"""

    def owns_scene_provider(self, provider: Any) -> bool:
        """只确认本次激活注册的实例，不能用第三方声明的页型名称或标记替代。"""
        return not self._closed and provider is not None and provider is self._scene_provider

    def __init__(self, ctx: Any = None, *, plugin_id: str = "builtin.display_controls",
                 scene_provider: Any = None) -> None:
        self._ctx = ctx
        self._scene_provider = scene_provider
        self._plugin_id = str(plugin_id or "builtin.display_controls")
        self._lock = threading.RLock()
        self._closed = False
        self._listeners: List[Listener] = []
        self._styles: Dict[str, Dict[str, Any]] = {}
        self._colormaps: Dict[str, str] = {}
        self._selected_colormap: Optional[str] = None
        self._colormap_catalog = ColormapCatalog(ctx)
        self._style_revisions: Dict[str, int] = {}
        self._histograms: Dict[str, Dict[str, Any]] = {}
        self._histogram_signatures: Dict[str, Any] = {}
        self._histogram_pending_signature: Dict[str, Any] = {}
        self._histogram_tokens: Dict[str, int] = {}
        self._histogram_compute_count = 0
        self._histogram_cache_hit_count = 0
        self._histogram_stale_ignored = 0
        self._camera_poses: Dict[str, Dict[str, float]] = {}
        self._flipped: Dict[str, bool] = {}
        self._smoothing: Dict[str, str] = {}
        self._rotations: Dict[str, RotationController] = {}
        # 旋转可用性缓存：数据服务代理未授权 drawing_ratio 时，由旋转控件按数据插件
        # 公开同步的启用状态回填，保证 rotation_allowed 与 UI 禁用状态一致。
        self._rotation_availability: Dict[str, bool] = {}
        self._intervals: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._bars: Dict[str, List[Any]] = {}
        self._interval_binder: Any = None
        self._param_write_depth = 0
        self._active_view_id: Optional[str] = None
        self._active_page_id: Optional[str] = None
        self._preview_scheduler: Any = None
        self._preview_delay_ms = int(ROTATION_PREVIEW_INTERVAL_MS)
        self._pending_rotation_previews: Dict[str, float] = {}
        self._preview_scheduled = False
        self._rotation_preview_dispatches = 0
        self._rotation_preview_coalesced = 0
        self._rotation_preview_cancelled = 0
        self._rotation_rejected = 0
        self._external_targets: Dict[str, ExternalDisplayTarget] = {}
        self._external_subscription: Any = None
        if ctx is not None:
            subscribe = getattr(ctx, "subscribe", None)
            if callable(subscribe):
                try:
                    self._external_subscription = subscribe(
                        EXTERNAL_STYLE_SYNC_TOPIC, self.handle_display_style_sync
                    )
                except Exception:
                    self._external_subscription = None

    # ------------------------------------------------------------------ 生命周期
    def health_check(self) -> bool:
        return not self._closed

    def close(self) -> None:
        subscription = None
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._listeners.clear()
            self._styles.clear()
            self._colormaps.clear()
            self._style_revisions.clear()
        self._colormap_catalog.dispose()
        with self._lock:
            self._histograms.clear()
            self._histogram_signatures.clear()
            self._histogram_pending_signature.clear()
            self._histogram_tokens.clear()
            self._camera_poses.clear()
            self._flipped.clear()
            self._smoothing.clear()
            self._rotations.clear()
            self._rotation_availability.clear()
            self._intervals.clear()
            self._bars.clear()
            self._external_targets.clear()
            self._interval_binder = None
            self._param_write_depth = 0
            self._active_view_id = None
            self._active_page_id = None
            self._preview_scheduler = None
            self._pending_rotation_previews.clear()
            self._preview_scheduled = False
            subscription = self._external_subscription
            self._external_subscription = None
        disposer = getattr(subscription, "dispose", None)
        if callable(disposer):
            try:
                disposer()
            except Exception:
                pass

    def _guard(self) -> None:
        if self._closed:
            raise StalePluginInstanceError("显示控制状态服务已停用。")

    def add_listener(self, callback: Listener) -> None:
        self._guard()
        if not callable(callback):
            raise TypeError("listener 必须是可调用对象。")
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Listener) -> None:
        with self._lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    def _notify(self, event: str, payload: Mapping[str, Any]) -> None:
        body = dict(payload)
        body.setdefault("plugin_id", self._plugin_id)
        with self._lock:
            listeners = list(self._listeners)
        for callback in listeners:
            try:
                callback(str(event), dict(body))
            except Exception:  # noqa: BLE001 - 单个界面回调失败不能打断状态更新
                pass
        publisher = getattr(self._ctx, "publish", None)
        if callable(publisher):
            try:
                publisher(f"{self._plugin_id}.{event}", dict(body))
            except Exception:  # noqa: BLE001 - Harness/已封口上下文不允许时忽略广播
                pass

    # ------------------------------------------------------------------ 底栏登记与重入保护
    def attach_interval_binder(self, binder: Any) -> None:
        self._guard()
        self._interval_binder = binder
        if binder is not None and callable(getattr(binder, "refresh", None)):
            try:
                binder.refresh()
            except Exception:  # noqa: BLE001 - 绑定失败不得打断插件激活
                pass

    def register_bar(self, kind: str, widget: Any) -> None:
        key = str(kind or "")
        if not key or widget is None:
            return
        with self._lock:
            items = self._bars.setdefault(key, [])
            if widget not in items:
                items.append(widget)
        binder = self._interval_binder
        if binder is not None and callable(getattr(binder, "bar_registered", None)):
            try:
                binder.bar_registered(key, widget)
            except Exception:  # noqa: BLE001
                pass

    def unregister_bar(self, kind: str, widget: Any) -> None:
        key = str(kind or "")
        with self._lock:
            items = self._bars.get(key)
            if items is not None:
                try:
                    items.remove(widget)
                except ValueError:
                    pass
                if not items:
                    self._bars.pop(key, None)
        binder = self._interval_binder
        if binder is not None and callable(getattr(binder, "bar_unregistered", None)):
            try:
                binder.bar_unregistered(key, widget)
            except Exception:  # noqa: BLE001
                pass

    def registered_bars(self, kind: str) -> Tuple[Any, ...]:
        with self._lock:
            return tuple(self._bars.get(str(kind or ""), ()))

    def begin_param_write(self) -> None:
        with self._lock:
            self._param_write_depth += 1

    def end_param_write(self) -> None:
        with self._lock:
            self._param_write_depth = max(0, self._param_write_depth - 1)

    @property
    def in_param_write(self) -> bool:
        with self._lock:
            return self._param_write_depth > 0

    # ------------------------------------------------------------------ 页面参数写回
    def _service(self, service_id: str) -> Any:
        ctx = self._ctx
        if ctx is None or self._closed:
            return None
        try:
            getter = getattr(ctx, "get_service", None)
            if not callable(getter):
                return None
            return getter(service_id, required=False)
        except Exception:
            return None

    def _page_id_for_view(self, view_id: Optional[str]) -> Optional[str]:
        vid = str(view_id or "")
        if not vid:
            return self._active_page_id
        workspace = self._service(CORE_WORKSPACE)
        if workspace is not None:
            try:
                for record in workspace.list_views() or ():
                    if str(getattr(record, "view_id", "")) == vid:
                        page_id = getattr(record, "page_id", None)
                        if page_id:
                            return str(page_id)
            except Exception:
                pass
        return self._active_page_id

    def _view_ids_for_page(self, page_id: Optional[str]) -> list:
        pid = str(page_id or "")
        if not pid:
            return []
        workspace = self._service(CORE_WORKSPACE)
        result = []
        if workspace is not None:
            try:
                for record in workspace.list_views() or ():
                    if str(getattr(record, "page_id", "") or "") == pid:
                        vid = str(getattr(record, "view_id", "") or "")
                        if vid:
                            result.append(vid)
            except Exception:
                pass
        return result

    def _source_id_for_page(self, page_id: Optional[str]) -> Optional[str]:
        key = self._page_key(page_id)
        page = self._workspace_page(key) if key else None
        source_id = getattr(page, "source_id", None) if page is not None else None
        text = str(source_id) if source_id is not None else ""
        return text or None

    def _dispatch_view_refresh(
        self,
        page_id: str,
        views: List[str],
        *,
        quality: str = "exact",
        cause: str = "display_style",
        display_only: bool = False,
    ) -> None:
        """优先走画布 ``request_refresh``（预览/精确分层与过期门控）；旧画布回退 ``refresh_view``。"""

        canvas = self._service(CORE_CANVAS)
        if canvas is None:
            return
        source_id = self._source_id_for_page(page_id)
        requester = getattr(canvas, "request_refresh", None)
        if callable(requester) and views:
            normalized = "preview" if str(quality) == "preview" else "exact"
            dispatched = True
            for index, vid in enumerate(views):
                try:
                    result = requester(
                        str(vid),
                        cause=str(cause or "display_style"),
                        quality=normalized,
                        page_id=str(page_id),
                        source_id=source_id,
                        display_only=bool(display_only),
                    )
                except Exception:
                    result = None
                if index == 0 and isinstance(result, Mapping) and result.get("ok") is False:
                    # 服务代理默认拒绝未列入 ICanvasService 契约的方法（KernelServiceDenial）。
                    dispatched = False
                    break
            if dispatched:
                return
        refresher = getattr(canvas, "refresh_view", None)
        if callable(refresher):
            for vid in views:
                try:
                    refresher(str(vid))
                except Exception:
                    pass

    def _write_page_params(
        self,
        page_id: Optional[str],
        params: Mapping[str, Any],
        *,
        view_id: Optional[str] = None,
        refresh: bool = True,
        quality: str = "exact",
        cause: str = "display_style",
        display_only: bool = False,
    ) -> Any:
        if self._closed:
            return None
        workspace = self._service(CORE_WORKSPACE)
        resolved_page = str(page_id) if page_id else self._page_id_for_view(view_id)
        if workspace is None or not resolved_page:
            return None
        self.begin_param_write()
        try:
            try:
                receipt = workspace.update_page_params(
                    resolved_page, dict(params), recompute=False
                )
            except Exception:
                receipt = None
            if refresh:
                views = []
                if view_id:
                    views.append(str(view_id))
                for vid in self._view_ids_for_page(resolved_page):
                    if vid not in views:
                        views.append(vid)
                self._dispatch_view_refresh(
                    resolved_page,
                    views,
                    quality=quality,
                    cause=cause,
                    display_only=display_only,
                )
            return receipt
        finally:
            self.end_param_write()

    def load_page_state(
        self,
        page_id: Optional[str],
        params: Mapping[str, Any],
        *,
        view_id: Optional[str] = None,
    ) -> None:
        """从页面参数回读显示状态（不触发写回与重算）。"""
        self._guard()
        if not isinstance(params, Mapping):
            return
        key = self._page_key(page_id)
        if key:
            raw_style = params.get("display_style")
            if isinstance(raw_style, Mapping):
                try:
                    if raw_style.get("display_mode") != INDEPENDENT_MODE:
                        candidate = with_display_mode(dict(raw_style), INDEPENDENT_MODE)
                    else:
                        candidate = dict(raw_style)
                    canonical = resolved_display_style(candidate)
                    with self._lock:
                        self._styles[key] = copy.deepcopy(canonical)
                except Exception:
                    pass
            if "colormap_snapshot" in params and isinstance(params.get("colormap_snapshot"), Mapping):
                self._colormap_catalog.register_frozen_snapshot(params["colormap_snapshot"])
            if "colormap" in params:
                name = str(params.get("colormap") or "").strip() or DEFAULT_COLORMAP
                with self._lock:
                    self._colormaps[key] = name
            raw_interval = params.get("axis_interval")
            if isinstance(raw_interval, Mapping):
                with self._lock:
                    self._intervals[(key, "axis")] = {
                        "space_key": str(params.get("axis_key") or ""),
                        "state": copy.deepcopy(dict(raw_interval)),
                    }
            raw_time = params.get("time_interval")
            if isinstance(raw_time, Mapping):
                time_state = copy.deepcopy(dict(raw_time))
                if str(time_state.get("axis_key") or "").strip() in ("", "delay"):
                    time_state["axis_key"] = "delay"
                    with self._lock:
                        self._intervals[(key, "time")] = {
                            "space_key": "delay",
                            "state": time_state,
                        }
        pose = params.get("camera_pose", params.get("camera"))
        if isinstance(pose, Mapping):
            vkey = str(view_id or "")
            with self._lock:
                base = self._camera_poses.get(vkey, default_camera_pose())
                self._camera_poses[vkey] = normalize_camera_pose(pose, base=base)
        if "e_flipped" in params:
            flipped_value = bool(params.get("e_flipped"))
            with self._lock:
                changed = bool(self._flipped.get(key, False)) != flipped_value
                self._flipped[key] = flipped_value
            if changed:
                self._notify(
                    "e_flipped_changed",
                    {
                        "page_id": key,
                        "view_id": str(view_id or ""),
                        "flipped": flipped_value,
                        "echo": True,
                    },
                )
        if DISPLAY_SMOOTHING_KEY in params:
            smoothing_value = normalize_display_smoothing(params.get(DISPLAY_SMOOTHING_KEY))
            with self._lock:
                changed_smooth = self._smoothing.get(key, SMOOTHING_OFF) != smoothing_value
                self._smoothing[key] = smoothing_value
            if changed_smooth:
                self._notify(
                    "display_smoothing_changed",
                    {
                        "page_id": key,
                        "view_id": str(view_id or ""),
                        "mode": smoothing_value,
                        "echo": True,
                    },
                )
        vkey = str(view_id or "")
        raw_rotation = params.get("rotation_deg")
        if raw_rotation is not None or (view_id is not None and vkey):
            try:
                value = float(raw_rotation) if raw_rotation is not None else 0.0
            except (TypeError, ValueError):
                value = 0.0
            with self._lock:
                controller = self._rotations.get(vkey)
                if controller is None:
                    controller = RotationController(vkey)
                    self._rotations[vkey] = controller
            changed = abs(controller.angle - value) > 1e-9 or controller.previewing
            if changed:
                controller.commit(value)
                if vkey:
                    self._notify(
                        "rotation_changed",
                        {
                            "view_id": vkey,
                            "angle": controller.angle,
                            "previewing": False,
                            "epoch": controller.epoch,
                            "echo": True,
                        },
                    )

    # ------------------------------------------------------------------ 当前聚焦
    @property
    def active_view_id(self) -> Optional[str]:
        return self._active_view_id

    @property
    def active_page_id(self) -> Optional[str]:
        return self._active_page_id

    def set_active(self, view_id: Optional[str], page_id: Optional[str]) -> None:
        self._guard()
        new_view = str(view_id) if view_id else None
        new_page = str(page_id) if page_id else None
        with self._lock:
            changed = new_view != self._active_view_id or new_page != self._active_page_id
            self._active_view_id = new_view
            self._active_page_id = new_page
        if changed:
            self._notify("active_changed", {"view_id": new_view, "page_id": new_page})

    # ------------------------------------------------------------------ 显示目标（可选协议）
    @staticmethod
    def _page_key(page_id: Optional[str]) -> str:
        return str(page_id) if page_id else ""

    def _workspace_page(self, page_id: str) -> Any:
        workspace = self._service(CORE_WORKSPACE)
        if workspace is None:
            return None
        getter = getattr(workspace, "get_page", None)
        if not callable(getter):
            return None
        try:
            return getter(str(page_id))
        except Exception:
            return None

    def _display_target(self, page_id: str) -> Optional[DisplayTarget]:
        key = self._page_key(page_id)
        if not key:
            return None
        page = self._workspace_page(key)
        if page is None:
            return None
        ctx = self._ctx
        if ctx is None:
            return None
        page_kind = str(getattr(page, "page_kind", "") or "")
        if not page_kind:
            return None
        try:
            contributions = ctx.contributions(EXT_PAGE_TYPES) or ()
        except Exception:
            return None
        for item in contributions:
            if str(getattr(item, "page_kind", "") or "") != page_kind:
                continue
            resolver = getattr(item, "display_target", None)
            if not callable(resolver):
                return None
            try:
                target = resolver(page)
            except Exception:
                return None
            if isinstance(target, DisplayTarget):
                return target
            return None
        return None

    def display_target(self, page_id: Optional[str] = None) -> Optional[DisplayTarget]:
        """返回页面当前显示目标（可选协议）；没有目标返回 None。"""

        self._guard()
        key = self._page_key(page_id if page_id is not None else self._active_page_id)
        if not key:
            return None
        external = self._external_target_for_key(key)
        if external is not None:
            return DisplayTarget(
                style=copy.deepcopy(dict(external.style)),
                write=lambda _updates: {},
                editable=bool(external.editable),
                writable=EXTERNAL_TARGET_WRITABLE,
                mixed=(),
                target_id=f"{external.kind}:{external.target_id or ''}",
            )
        return self._display_target(key)

    # ------------------------------------------------------------------ 外部显示目标（事件同步）
    @staticmethod
    def _parse_external_target(raw: Any) -> Tuple[str, Optional[str]]:
        kind = ""
        target_id: Optional[str] = None
        if isinstance(raw, Mapping):
            kind = str(raw.get("kind") or raw.get("type") or "")
            target_id = raw.get("id", raw.get("target_id"))
        elif isinstance(raw, (list, tuple)) and len(raw) >= 2:
            kind = str(raw[0] or "")
            target_id = raw[1]
        kind = kind.strip().lower()
        if target_id is not None:
            target_id = str(target_id)
            if not target_id:
                target_id = None
        return kind, target_id

    def _external_target_for_key(self, key: str) -> Optional[ExternalDisplayTarget]:
        with self._lock:
            return self._external_targets.get(key)

    def external_display_target(
        self, page_id: Optional[str] = None
    ) -> Optional[ExternalDisplayTarget]:
        """返回页面当前的外部显示目标（局部增强选中的区域 / 共同样式 / 全部显示）。"""

        self._guard()
        key = self._page_key(page_id if page_id is not None else self._active_page_id)
        if not key:
            return None
        return self._external_target_for_key(key)

    def _notify_external_echo(self, key: str) -> None:
        """把外部目标样式回显给卡片（只更新内存态与监听器，不写页面参数）。"""
        try:
            style = self.display_style(key)
            colormap = self.colormap(key)
        except Exception:
            return
        self._notify(
            "style_changed",
            {
                "page_id": key,
                "style": copy.deepcopy(style),
                "colormap": colormap,
                "echo": True,
            },
        )

    def handle_display_style_sync(self, payload: Any = None) -> bool:
        """消费 ``builtin.local_enhancement.display_style_sync`` 事件。

        目标切换回背景时清除外部目标（恢复页面级写入）；其他目标只更新内存
        目标与卡片回显，不触碰页面参数。返回事件是否被处理。
        """
        if self._closed or not isinstance(payload, Mapping):
            return False
        key = self._page_key(payload.get("page_id"))
        if not key:
            return False
        kind, target_id = self._parse_external_target(payload.get("target"))
        if kind in ("", "background"):
            with self._lock:
                self._external_targets.pop(key, None)
            self._notify_external_echo(key)
            return True
        raw_style = payload.get("style")
        if not isinstance(raw_style, Mapping):
            return False
        with self._lock:
            previous = self._external_targets.get(key)
            fallback_colormap = str(self._colormaps.get(key, DEFAULT_COLORMAP) or DEFAULT_COLORMAP)
        colormap = str(payload.get("colormap") or "").strip()
        if not colormap:
            colormap = (
                str(previous.colormap or "").strip()
                if previous is not None
                else ""
            ) or fallback_colormap
        editable_raw = payload.get("editable", True)
        editable = bool(editable_raw)
        target = ExternalDisplayTarget(
            kind=kind,
            target_id=target_id,
            style=copy.deepcopy(dict(raw_style)),
            colormap=colormap,
            editable=editable,
        )
        with self._lock:
            self._external_targets[key] = target
        self._notify_external_echo(key)
        return True

    def _external_write(
        self,
        key: str,
        target: ExternalDisplayTarget,
        style: Mapping[str, Any],
    ) -> Dict[str, Any]:
        if not target.editable:
            return self.display_style(key)
        updated = copy.deepcopy(dict(style))
        with self._lock:
            current = self._external_targets.get(key)
            if current is None:
                return self.display_style(key)
            updated_target = ExternalDisplayTarget(
                kind=current.kind,
                target_id=current.target_id,
                style=copy.deepcopy(updated),
                colormap=current.colormap,
                editable=current.editable,
            )
            self._external_targets[key] = updated_target
        self._notify(
            "style_changed",
            {
                "page_id": key,
                "style": copy.deepcopy(updated),
                "target": True,
                "external_target": [
                    updated_target.kind,
                    updated_target.target_id,
                ],
            },
        )
        return self.display_style(key)

    @staticmethod
    def _merge_target_style(base: Dict[str, Any], target: DisplayTarget) -> None:
        style = target.style if isinstance(target.style, Mapping) else {}
        for key, value in style.items():
            try:
                if key == "levels":
                    if isinstance(value, (list, tuple)) and len(value) == 3:
                        current = tuple(base.get("levels", (0.0, 50.0, 100.0)))
                        if len(current) != 3:
                            current = (0.0, 50.0, 100.0)
                        base["levels"] = tuple(
                            float(current[index]) if item is None else float(item)
                            for index, item in enumerate(value)
                        )
                elif key == "colormap_range":
                    if isinstance(value, (list, tuple)) and len(value) == 2:
                        current = tuple(base.get("colormap_range", (0.0, 1.0)))
                        if len(current) != 2:
                            current = (0.0, 1.0)
                        base["colormap_range"] = tuple(
                            float(current[index]) if item is None else float(item)
                            for index, item in enumerate(value)
                        )
                elif value is not None:
                    base[str(key)] = copy.deepcopy(value)
            except (TypeError, ValueError):
                continue

    def _target_write(
        self,
        page_id: str,
        target: DisplayTarget,
        updates: Mapping[str, Any],
        *,
        quality: str = "exact",
        cause: str = "display_style",
        display_only: bool = False,
        refresh: bool = True,
    ) -> Dict[str, Any]:
        key = self._page_key(page_id)
        if not target.editable:
            return self.display_style(key)
        filtered = {
            str(name): copy.deepcopy(value)
            for name, value in updates.items()
            if value is not None and target.supports(str(name))
        }
        if not filtered:
            return self.display_style(key)
        try:
            params = target.write(dict(filtered))
        except Exception:
            params = None
        if isinstance(params, Mapping) and params:
            self._write_page_params(
                key,
                dict(params),
                refresh=refresh,
                quality=quality,
                cause=cause,
                display_only=display_only,
            )
        style = self.display_style(key)
        self._notify("style_changed", {"page_id": key, "style": copy.deepcopy(style), "target": True})
        return style

    def refresh_page_state(self, page_id: Optional[str], params: Mapping[str, Any]) -> None:
        """外部页面参数更新后回读状态，并在当前聚焦页触发控件同步。"""

        self._guard()
        key = self._page_key(page_id)
        if not key:
            return
        self.load_page_state(key, params if isinstance(params, Mapping) else {})
        if key == self._page_key(self._active_page_id):
            payload: Dict[str, Any] = {
                "page_id": key,
                "style": self.display_style(key),
            }
            if self._external_target_for_key(key) is not None:
                # 外部目标激活时广播的是目标样式（卡片回显），不得让局部增强当成编辑提交。
                payload["echo"] = True
            self._notify("style_changed", payload)

    # ------------------------------------------------------------------ 显示样式
    def display_style(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        self._guard()
        key = self._page_key(page_id)
        with self._lock:
            style = self._styles.get(key)
            if style is None:
                style = new_display_style()
            result = copy.deepcopy(style)
        external = self._external_target_for_key(key)
        if external is not None:
            self._merge_target_style(result, DisplayTarget(style=external.style))
            return result
        target = self._display_target(key)
        if target is not None:
            self._merge_target_style(result, target)
        return result

    def set_display_style(
        self,
        page_id: Optional[str],
        style: Any,
        *,
        quality: str = "exact",
        cause: str = "display_style",
        display_only: bool = False,
    ) -> Dict[str, Any]:
        self._guard()
        key = self._page_key(page_id)
        if not isinstance(style, Mapping):
            style = new_display_style()
        external = self._external_target_for_key(key)
        if external is not None:
            if not style.get("display_mode") == INDEPENDENT_MODE:
                canonical = with_display_mode(dict(style), INDEPENDENT_MODE)
            else:
                canonical = dict(style)
            canonical = resolved_display_style(canonical)
            return self._external_write(key, external, canonical)
        target = self._display_target(key)
        if target is not None:
            updates: Dict[str, Any] = {}
            if style.get("levels") is not None:
                updates["levels"] = style.get("levels")
            if style.get("colormap_range") is not None:
                updates["colormap_range"] = style.get("colormap_range")
            if style.get("intensity_map") is not None:
                updates["intensity_map"] = style.get("intensity_map")
            if style.get("colormap") is not None:
                updates["colormap"] = style.get("colormap")
            if updates:
                return self._target_write(
                    key,
                    target,
                    updates,
                    quality=quality,
                    cause=cause,
                    display_only=display_only,
                )
            return self.display_style(key)
        if not style.get("display_mode") == INDEPENDENT_MODE:
            canonical = with_display_mode(dict(style), INDEPENDENT_MODE)
        else:
            canonical = dict(style)
        canonical = resolved_display_style(canonical)
        with self._lock:
            self._styles[key] = copy.deepcopy(canonical)
        self._write_page_params(
            key,
            {"display_style": copy.deepcopy(canonical)},
            quality=quality,
            cause=cause,
            display_only=display_only,
        )
        self._notify("style_changed", {"page_id": key, "style": copy.deepcopy(canonical)})
        return copy.deepcopy(canonical)

    def update_display_style(
        self,
        page_id: Optional[str],
        *,
        levels: Optional[Tuple[float, float, float]] = None,
        colormap_range: Optional[Tuple[float, float]] = None,
        opacity_points: Optional[Any] = None,
        opacity_interpolation: Optional[str] = None,
        opacity_segments: Optional[Any] = None,
        opacity_mode: Optional[str] = None,
        quality: str = "exact",
        cause: str = "display_style",
        display_only: bool = False,
    ) -> Dict[str, Any]:
        self._guard()
        key = self._page_key(page_id)
        external = self._external_target_for_key(key)
        if external is not None:
            current = self.display_style(key)
            points_changed = opacity_points is not None
            interpolation_changed = opacity_interpolation is not None
            opacity_section = (
                current.get("opacity")
                if isinstance(current.get("opacity"), Mapping)
                else {}
            )
            points = normalize_opacity_points(
                opacity_points
                if points_changed
                else opacity_section.get("points")
            )
            if interpolation_changed:
                interpolation = normalize_opacity_interpolation(
                    opacity_interpolation, OPACITY_LINEAR
                )
            else:
                interpolation = normalize_opacity_interpolation(
                    opacity_section.get("interpolation"), OPACITY_LINEAR
                )
            segments = opacity_segments
            if segments is None and not points_changed and not interpolation_changed:
                segments = opacity_section.get("segments")
            style = new_display_style(
                levels if levels is not None else current.get("levels"),
                opacity_mode
                if opacity_mode is not None
                else current.get("opacity_mode"),
                colormap_range
                if colormap_range is not None
                else current.get("colormap_range"),
                points,
                opacity_interpolation=interpolation,
                opacity_segments=segments,
            )
            return self._external_write(key, external, resolved_display_style(style))
        target = self._display_target(key)
        if target is not None:
            updates: Dict[str, Any] = {}
            if levels is not None:
                updates["levels"] = tuple(levels)
            if colormap_range is not None:
                updates["colormap_range"] = tuple(colormap_range)
            if opacity_mode is not None:
                updates["intensity_map"] = str(opacity_mode)
            if updates:
                return self._target_write(
                    key,
                    target,
                    updates,
                    quality=quality,
                    cause=cause,
                    display_only=display_only,
                )
            return self.display_style(key)
        current = self.display_style(page_id)
        points_changed = opacity_points is not None
        interpolation_changed = opacity_interpolation is not None
        points = normalize_opacity_points(
            opacity_points if points_changed else current["opacity"].get("points")
        )
        if interpolation_changed:
            interpolation = normalize_opacity_interpolation(opacity_interpolation, OPACITY_LINEAR)
        else:
            interpolation = normalize_opacity_interpolation(
                current["opacity"].get("interpolation"), OPACITY_LINEAR
            )
        segments = opacity_segments
        if (
            segments is None
            and not points_changed
            and not interpolation_changed
        ):
            segments = current["opacity"].get("segments")
        style = new_display_style(
            levels if levels is not None else current["levels"],
            opacity_mode if opacity_mode is not None else current["opacity_mode"],
            colormap_range if colormap_range is not None else current["colormap_range"],
            points,
            opacity_interpolation=interpolation,
            opacity_segments=segments,
        )
        return self.set_display_style(
            page_id,
            style,
            quality=quality,
            cause=cause,
            display_only=display_only,
        )

    def set_levels(
        self,
        page_id: Optional[str],
        low: Any,
        gray: Any,
        high: Any,
        *,
        quality: str = "exact",
        cause: str = "levels",
        display_only: bool = False,
    ) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            levels=(float(low), float(gray), float(high)),
            quality=quality,
            cause=cause,
            display_only=display_only,
        )

    def set_colormap_range(
        self,
        page_id: Optional[str],
        low: Any,
        high: Any,
        *,
        quality: str = "exact",
        cause: str = "colormap_range",
        display_only: bool = False,
    ) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            colormap_range=(float(low), float(high)),
            quality=quality,
            cause=cause,
            display_only=display_only,
        )

    def set_opacity_points(
        self,
        page_id: Optional[str],
        points: Any,
        *,
        interpolation: Optional[str] = None,
        segments: Optional[Any] = None,
        quality: str = "exact",
        cause: str = "opacity",
        display_only: bool = False,
    ) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            opacity_points=points,
            opacity_interpolation=interpolation,
            opacity_segments=segments,
            quality=quality,
            cause=cause,
            display_only=display_only,
        )

    def set_opacity_interpolation(
        self,
        page_id: Optional[str],
        interpolation: Any,
        *,
        quality: str = "exact",
        cause: str = "opacity",
        display_only: bool = False,
    ) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            opacity_interpolation=str(interpolation),
            quality=quality,
            cause=cause,
            display_only=display_only,
        )

    # ------------------------------------------------------------------ 色带
    def colormap(self, page_id: Optional[str] = None) -> str:
        self._guard()
        key = self._page_key(page_id)
        external = self._external_target_for_key(key)
        if external is not None and str(external.colormap or "").strip():
            return str(external.colormap).strip()
        target = self._display_target(key)
        if target is not None and isinstance(target.style, Mapping):
            raw = target.style.get("colormap")
            if raw is not None and str(raw).strip():
                return str(raw).strip()
        with self._lock:
            return str(self._colormaps.get(key, DEFAULT_COLORMAP) or DEFAULT_COLORMAP)

    def _surface_kind_for_page(self, page: Any) -> Optional[str]:
        """解析页面渲染面类型（``surface_kind_for(page)`` 优先，回退 ``surface_kind``）。"""
        if page is None:
            return None
        ctx = self._ctx
        if ctx is None:
            return None
        page_kind = str(getattr(page, "page_kind", "") or "")
        if not page_kind:
            return None
        try:
            contributions = ctx.contributions(EXT_PAGE_TYPES) or ()
        except Exception:
            return None
        for item in contributions:
            if str(getattr(item, "page_kind", "") or "") != page_kind:
                continue
            resolver = getattr(item, "surface_kind_for", None)
            if callable(resolver):
                try:
                    resolved = resolver(page)
                except Exception:
                    resolved = None
                if isinstance(resolved, str) and resolved.strip():
                    return resolved.strip()
            static_kind = str(getattr(item, "surface_kind", "") or "").strip()
            return static_kind or None
        return None

    def _colormap_page_ids(self, fallback_page_id: Optional[str] = None) -> List[str]:
        """收集当前所有使用色带的打开视图所绑定的去重 ``page_id`` 列表（保持顺序）。"""
        fallback_key = self._page_key(
            fallback_page_id if fallback_page_id is not None else self._active_page_id
        )
        page_ids: List[str] = []
        seen: set = set()
        workspace = self._service(CORE_WORKSPACE)
        if workspace is not None:
            try:
                views = list(workspace.list_views() or ())
            except Exception:
                views = []
            for view in views:
                pid = self._page_key(getattr(view, "page_id", None))
                if not pid or pid in seen:
                    continue
                page = self._workspace_page(pid)
                surface_kind = self._surface_kind_for_page(page)
                if surface_kind is not None:
                    if surface_kind not in ("2d", "3d"):
                        continue
                elif pid != fallback_key:
                    continue
                seen.add(pid)
                page_ids.append(pid)
        if fallback_key and fallback_key not in seen:
            page = self._workspace_page(fallback_key)
            surface_kind = self._surface_kind_for_page(page)
            if surface_kind is None or surface_kind in ("2d", "3d"):
                page_ids.append(fallback_key)
        return page_ids

    def on_view_mounting(self, payload: Mapping[str, Any]) -> None:
        """仅继承用户全局选择，未选择时保留页面自身的色带。"""
        value = self._selected_colormap
        if self._closed or not value:
            return
        pid = payload.get("page_id")
        page = self._workspace_page(pid)
        if self._surface_kind_for_page(page) not in ("2d", "3d"):
            return
        params = page.provenance.get("params") or {}
        if params.get("colormap") == value and self.colormap(pid) == value:
            return
        self.set_colormap(pid, value, refresh=False)

    def set_colormap_for_all_views(
        self,
        name: Any,
        *,
        page_id: Optional[str] = None,
        quality: str = "exact",
        cause: str = "colormap",
        display_only: bool = True,
    ) -> str:
        """应用到已打开的色带视图，并记住后续视图应继承的色带。"""
        self._guard()
        value = str(name or "").strip() or DEFAULT_COLORMAP
        self._selected_colormap = value
        fallback_key = self._page_key(
            page_id if page_id is not None else self._active_page_id
        )
        target_pages = self._colormap_page_ids(fallback_page_id=page_id)
        for pid in target_pages:
            if pid != fallback_key:
                page = self._workspace_page(pid)
                provenance = getattr(page, "provenance", None) if page is not None else None
                params = provenance.get("params") if isinstance(provenance, Mapping) else None
                if (
                    isinstance(params, Mapping)
                    and str(params.get("colormap") or "").strip() == value
                    and self.colormap(pid) == value
                ):
                    continue
            self.set_colormap(
                pid,
                value,
                quality=quality,
                cause=cause,
                display_only=display_only,
            )
        return value

    def set_colormap(
        self,
        page_id: Optional[str],
        name: Any,
        *,
        quality: str = "exact",
        cause: str = "colormap",
        display_only: bool = False,
        refresh: bool = True,
    ) -> str:
        self._guard()
        key = self._page_key(page_id)
        value = str(name or "").strip() or DEFAULT_COLORMAP
        snap = self._colormap_catalog.snapshot(value) if value not in set(self._builtin_colormap_names()) else None
        params_payload: Dict[str, Any] = {"colormap": value}
        if snap is not None:
            params_payload["colormap_snapshot"] = snap
        external = self._external_target_for_key(key)
        if external is not None:
            with self._lock:
                self._colormaps[key] = value
                current = self._external_targets.get(key)
                if current is not None:
                    self._external_targets[key] = ExternalDisplayTarget(
                        kind=current.kind,
                        target_id=current.target_id,
                        style=current.style,
                        colormap=value,
                        editable=current.editable,
                    )
            self._write_page_params(
                key,
                params_payload,
                refresh=refresh,
                quality=quality,
                cause=cause,
                display_only=display_only,
            )
            self._notify(
                "style_changed",
                {"page_id": key, "colormap": value, "echo": True},
            )
            return value
        target = self._display_target(key)
        if target is not None and target.editable and target.supports("colormap"):
            with self._lock:
                self._colormaps[key] = value
            self._target_write(
                key,
                target,
                params_payload,
                refresh=refresh,
                quality=quality,
                cause=cause,
                display_only=display_only,
            )
            return value
        with self._lock:
            self._colormaps[key] = value
        self._write_page_params(
            key,
            params_payload,
            refresh=refresh,
            quality=quality,
            cause=cause,
            display_only=display_only,
        )
        self._notify("style_changed", {"page_id": key, "colormap": value})
        return value

    # ------------------------------------------------------------------ 具名色带与按页样式读写
    @staticmethod
    def _builtin_colormap_names() -> Tuple[str, ...]:
        from bandscope.rendering.color_mapping import COLORMAP_OPTIONS

        return tuple(COLORMAP_OPTIONS)

    @property
    def colormap_catalog(self) -> ColormapCatalog:
        return self._colormap_catalog

    def refresh_colormaps(self) -> Tuple[str, ...]:
        self._guard()
        names = self._colormap_catalog.refresh()
        self._notify("colormaps_changed", {"colormaps": list(names)})
        return names

    def list_colormaps(self) -> Tuple[Dict[str, Any], ...]:
        self._guard()
        return self._colormap_catalog.list_entries()

    def colormap_snapshot(self, name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        self._guard()
        resolved = str(name or self.colormap(None) or DEFAULT_COLORMAP).strip()
        return self._colormap_catalog.snapshot(resolved)

    def restore_colormap_snapshot(self, snapshot: Mapping[str, Any]) -> bool:
        self._guard()
        return self._colormap_catalog.register_frozen_snapshot(snapshot) is not None

    def read_page_display_style(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        """按页读取规范显示样式、具名色带与快照（供外部插件与持久化只读使用）。"""
        self._guard()
        key = self._page_key(page_id)
        cmap = self.colormap(key)
        style = self.display_style(key)
        with self._lock:
            rev = int(self._style_revisions.get(key, 0))
        return {
            "page_id": key,
            "colormap": cmap,
            "colormap_snapshot": self._colormap_catalog.snapshot(cmap),
            "display_style": copy.deepcopy(style),
            "revision": rev,
        }

    def commit_page_display_style(
        self,
        page_id: Optional[str],
        updates: Mapping[str, Any],
        *,
        preview: bool = False,
    ) -> Dict[str, Any]:
        """按页提交（或预览）显示样式与具名色带，同步广播 ``builtin.display_controls.style_changed``。"""
        self._guard()
        key = self._page_key(page_id)
        payload = dict(updates or {})
        quality = "preview" if preview else "exact"
        if "colormap_snapshot" in payload and isinstance(payload["colormap_snapshot"], Mapping):
            self._colormap_catalog.register_frozen_snapshot(payload["colormap_snapshot"])
        if "colormap" in payload and payload["colormap"] is not None:
            self.set_colormap(
                key,
                payload["colormap"],
                quality=quality,
                cause="display_style_preview" if preview else "display_style_commit",
                display_only=bool(preview),
            )
        style_fields = {
            k: v
            for k, v in payload.items()
            if k in ("levels", "colormap_range", "intensity_map", "opacity_points", "opacity_interpolation", "display_style")
        }
        if "display_style" in style_fields and isinstance(style_fields["display_style"], Mapping):
            raw_ds = dict(style_fields.pop("display_style"))
            for sub_k, sub_v in raw_ds.items():
                if sub_k in ("levels", "colormap_range", "intensity_map", "opacity_points", "opacity_interpolation"):
                    style_fields.setdefault(sub_k, sub_v)
        if style_fields:
            self.update_display_style(
                key,
                quality=quality,
                cause="display_style_preview" if preview else "display_style_commit",
                display_only=bool(preview),
                **style_fields,
            )
        with self._lock:
            if not preview:
                self._style_revisions[key] = int(self._style_revisions.get(key, 0)) + 1
            rev = int(self._style_revisions.get(key, 0))
        snapshot = self.read_page_display_style(key)
        snapshot["preview"] = bool(preview)
        snapshot["revision"] = rev
        self._notify("style_changed", {"page_id": key, "preview": bool(preview), "revision": rev, "colormap": snapshot["colormap"]})
        return snapshot

    # ------------------------------------------------------------------ 累计直方图
    @staticmethod
    def _param_digest(value: Any, *, depth: int = 0) -> Any:
        """把页面参数/元数据归一成可比较的稳定签名片段（不含显示映射键）。"""

        if depth > 8:
            return ("depth", type(value).__name__)
        if value is None or isinstance(value, (bool, int, str)):
            return value
        if isinstance(value, float):
            return round(value, 9) if math.isfinite(value) else str(value)
        if isinstance(value, np.generic):
            return DisplayControlsService._param_digest(value.item(), depth=depth)
        if isinstance(value, np.ndarray):
            return (
                "ndarray",
                tuple(int(size) for size in value.shape),
                str(value.dtype),
                int(id(value)),
            )
        if isinstance(value, Mapping):
            return (
                "map",
                tuple(
                    sorted(
                        (
                            str(name),
                            DisplayControlsService._param_digest(item, depth=depth + 1),
                        )
                        for name, item in value.items()
                        if str(name) not in _DISPLAY_ONLY_PARAMS
                    )
                ),
            )
        if isinstance(value, (list, tuple)):
            if len(value) > 64:
                return ("seq", type(value).__name__, len(value), int(id(value)))
            return (
                "seq",
                tuple(
                    DisplayControlsService._param_digest(item, depth=depth + 1)
                    for item in value
                ),
            )
        return (type(value).__name__, repr(value))

    def histogram_signature(self, page_id: Optional[str], snapshot: Any) -> Tuple[Any, ...]:
        """按「页 + 数据/冻结范围」生成直方图签名；颜色/色带/相机等显示映射不参与。"""

        self._guard()
        key = self._page_key(page_id)
        meta = getattr(snapshot, "metadata", None)
        if not isinstance(meta, Mapping):
            meta = {}
        array = np.asarray(getattr(snapshot, "array", snapshot))
        digest = self._param_digest
        parts: List[Any] = [
            key,
            str(getattr(snapshot, "source_id", "") or ""),
            str(getattr(snapshot, "kind", "") or ""),
            str(getattr(snapshot, "scope", "") or ""),
            int(getattr(snapshot, "data_generation", 0) or 0),
            tuple(int(size) for size in array.shape),
            str(array.dtype),
        ]
        for name in _HISTOGRAM_METADATA_KEYS:
            parts.append((name, digest(meta.get(name))))
        try:
            rotation_attr = round(float(getattr(snapshot, "rotation_deg", 0.0) or 0.0), 6)
        except (TypeError, ValueError):
            rotation_attr = 0.0
        parts.append(
            (
                "attrs",
                digest(getattr(snapshot, "frame_index", None)),
                digest(getattr(snapshot, "time_interval", None)),
                rotation_attr,
                bool(getattr(snapshot, "e_flipped", False)),
                bool(getattr(snapshot, "z_rotated", False)),
            )
        )
        if key:
            page = self._workspace_page(key)
            provenance = getattr(page, "provenance", None)
            params = provenance.get("params") if isinstance(provenance, Mapping) else None
            if isinstance(params, Mapping):
                parts.append(("params", digest(params)))
        return tuple(parts)

    def histogram_for_array(self, array: Any) -> Dict[str, Any]:
        self._guard()
        if array is None:
            array = np.asarray([], dtype=np.float64)
        values = np.asarray(array)
        return cumulative_histogram(values)

    def histogram_for_snapshot(self, snapshot: Any) -> Dict[str, Any]:
        self._guard()
        if snapshot is None:
            return cumulative_histogram(np.asarray([], dtype=np.float64))
        return cumulative_histogram(np.asarray(getattr(snapshot, "array", snapshot)))

    def compute_histogram_array(self, array: Any) -> Dict[str, Any]:
        """后台线程调用的纯计算入口（无 Qt；关闭后拒绝）。"""

        self._guard()
        if array is None:
            array = np.asarray([], dtype=np.float64)
        return cumulative_histogram(np.asarray(array))

    def histogram(self, page_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        self._guard()
        key = self._page_key(page_id)
        with self._lock:
            cached = self._histograms.get(key)
            return copy.deepcopy(cached) if isinstance(cached, Mapping) else None

    def histogram_stats(self) -> Dict[str, int]:
        """直方图刷新计数插桩：完成次数 / 缓存命中 / 过期丢弃。"""

        with self._lock:
            return {
                "computes": int(self._histogram_compute_count),
                "cache_hits": int(self._histogram_cache_hit_count),
                "stale_discarded": int(self._histogram_stale_ignored),
            }

    def plan_histogram_update(
        self, page_id: Optional[str], snapshot: Any
    ) -> Optional[Dict[str, Any]]:
        """按签名判断是否需要重算；需要时返回后台任务描述，缓存命中/在算返回 None。"""

        self._guard()
        key = self._page_key(page_id)
        if not key or snapshot is None:
            return None
        signature = self.histogram_signature(key, snapshot)
        with self._lock:
            if key in self._histograms and self._histogram_signatures.get(key) == signature:
                self._histogram_cache_hit_count += 1
                return None
            if self._histogram_pending_signature.get(key) == signature:
                self._histogram_cache_hit_count += 1
                return None
            token = int(self._histogram_tokens.get(key, 0)) + 1
            self._histogram_tokens[key] = token
            self._histogram_pending_signature[key] = signature
        return {
            "page_id": key,
            "token": token,
            "signature": signature,
            "array": np.asarray(getattr(snapshot, "array", snapshot)),
        }

    def histogram_job_current(self, job: Any) -> bool:
        if self._closed or not isinstance(job, Mapping):
            return False
        key = self._page_key(job.get("page_id"))
        with self._lock:
            return (
                self._histogram_tokens.get(key) == job.get("token")
                and self._histogram_pending_signature.get(key) == job.get("signature")
            )

    def apply_histogram_result(
        self,
        page_id: Optional[str],
        token: int,
        signature: Any,
        histogram: Any,
    ) -> bool:
        """应用后台结果：仅当页/代次/签名仍是最新时落地并广播，否则丢弃。"""

        with self._lock:
            if self._closed:
                return False
            key = self._page_key(page_id)
            if (
                self._histogram_tokens.get(key) != token
                or self._histogram_pending_signature.get(key) != signature
                or not isinstance(histogram, Mapping)
            ):
                self._histogram_stale_ignored += 1
                return False
            self._histogram_pending_signature.pop(key, None)
            self._histograms[key] = histogram
            self._histogram_signatures[key] = signature
            self._histogram_compute_count += 1
        self._notify("histogram_changed", {"page_id": key, "histogram": histogram})
        return True

    def update_histogram_for_snapshot(
        self, page_id: Optional[str], snapshot: Any
    ) -> Optional[Dict[str, Any]]:
        self._guard()
        key = self._page_key(page_id)
        if not key or snapshot is None:
            return None
        signature = self.histogram_signature(key, snapshot)
        hist = self.histogram_for_snapshot(snapshot)
        with self._lock:
            self._histograms[key] = hist
            self._histogram_signatures[key] = signature
            self._histogram_pending_signature.pop(key, None)
        self._notify("histogram_changed", {"page_id": key, "histogram": hist})
        return hist

    def forget_page(self, page_id: Optional[str]) -> None:
        """页面删除后清理该页的直方图/区间缓存，使在途结果自然过期。"""

        if self._closed:
            return
        key = self._page_key(page_id)
        if not key:
            return
        with self._lock:
            self._histograms.pop(key, None)
            self._histogram_signatures.pop(key, None)
            self._histogram_pending_signature.pop(key, None)
            self._histogram_tokens.pop(key, None)
            self._flipped.pop(key, None)
            self._smoothing.pop(key, None)
            for record_key in [item for item in self._intervals if item[0] == key]:
                self._intervals.pop(record_key, None)

    def forget_view(self, view_id: Optional[str]) -> None:
        """视图关闭后清理该视图的相机、旋转与弹出状态记忆。"""

        if self._closed:
            return
        key = str(view_id or "")
        if not key:
            return
        with self._lock:
            self._camera_poses.pop(key, None)
            self._rotations.pop(key, None)
            self._rotation_availability.pop(key, None)
            self._pending_rotation_previews.pop(key, None)
        self._notify("view_closed", {"view_id": key})

    def sync_camera_pose_from_canvas(
        self, view_id: Optional[str], pose: Mapping[str, Any]
    ) -> Optional[Dict[str, float]]:
        """画布端相机变化（首次复位或鼠标交互）回写内存态与卡片，不回写页面参数。"""
        self._guard()
        key = str(view_id or "")
        if not key or not isinstance(pose, Mapping):
            return None
        with self._lock:
            base = self._camera_poses.get(key, default_camera_pose())
            merged = normalize_camera_pose(pose, base=base)
            self._camera_poses[key] = merged
        self._notify("camera_changed", {"view_id": key, "pose": dict(merged), "echo": True})
        return dict(merged)

    # ------------------------------------------------------------------ 相机姿态
    def camera_pose(self, view_id: Optional[str] = None) -> Dict[str, float]:
        self._guard()
        key = str(view_id or "")
        with self._lock:
            pose = self._camera_poses.get(key)
            if pose is None:
                pose = default_camera_pose()
            return dict(pose)

    def set_camera_pose(
        self,
        view_id: Optional[str],
        pose: Any,
        *,
        field: Optional[str] = None,
    ) -> Dict[str, float]:
        self._guard()
        key = str(view_id or "")
        with self._lock:
            base = self._camera_poses.get(key, default_camera_pose())
        merged = normalize_camera_pose(pose, base=base, field=field)
        with self._lock:
            self._camera_poses[key] = merged
        page_id = self._page_id_for_view(key)
        self._write_page_params(
            page_id, {"camera_pose": dict(merged)}, view_id=key or None
        )
        self._notify("camera_changed", {"view_id": key, "pose": dict(merged), "field": field})
        return dict(merged)

    def apply_camera_preset(
        self, view_id: Optional[str], preset: Any
    ) -> Optional[Dict[str, float]]:
        """应用 1.x 相机视角预设（3d / xy / xz / yz），保留当前距离。"""
        self._guard()
        angles = CAMERA_PRESET_ANGLES.get(str(preset or "").strip().lower())
        if angles is None:
            return None
        azimuth, elevation, roll = angles
        key = str(view_id or "")
        if not key:
            key = str(self._active_view_id or "")
        return self.set_camera_pose(
            key,
            {"azimuth": azimuth, "elevation": elevation, "roll": roll},
        )

    # ------------------------------------------------------------------ 图像翻转（e_flipped）
    def _resolve_flip_page_key(
        self, page_id: Optional[str] = None, view_id: Optional[str] = None
    ) -> str:
        key = self._page_key(page_id)
        if not key and view_id:
            key = self._page_key(self._page_id_for_view(str(view_id)))
        if not key:
            key = self._page_key(self._active_page_id)
        return key

    def _e_flipped_from_page(self, key: str) -> Optional[bool]:
        if not key:
            return None
        page = self._workspace_page(key)
        provenance = getattr(page, "provenance", None) if page is not None else None
        params = provenance.get("params") if isinstance(provenance, Mapping) else None
        if isinstance(params, Mapping) and "e_flipped" in params:
            return bool(params.get("e_flipped"))
        return None

    def e_flipped(
        self, page_id: Optional[str] = None, *, view_id: Optional[str] = None
    ) -> bool:
        """当前（或指定）页面的图像翻转状态；页面参数为回读来源。"""
        self._guard()
        key = self._resolve_flip_page_key(page_id, view_id)
        with self._lock:
            cached = self._flipped.get(key)
        if cached is not None:
            return bool(cached)
        from_page = self._e_flipped_from_page(key)
        if from_page is not None:
            with self._lock:
                self._flipped[key] = from_page
            return bool(from_page)
        return False

    def set_e_flipped(
        self,
        flipped: Any,
        page_id: Optional[str] = None,
        *,
        view_id: Optional[str] = None,
        persist: bool = True,
    ) -> bool:
        """写入页面参数 ``e_flipped``（仅显示方向，不重算原始数据）。"""
        self._guard()
        value = bool(flipped)
        key = self._resolve_flip_page_key(page_id, view_id)
        with self._lock:
            changed = bool(self._flipped.get(key, False)) != value
            if key:
                self._flipped[key] = value
        resolved_view = str(view_id or "")
        if persist and key:
            self._write_page_params(
                key,
                {"e_flipped": value},
                view_id=resolved_view or None,
                cause="e_flipped",
                display_only=False,
            )
        self._notify(
            "e_flipped_changed",
            {
                "page_id": key,
                "view_id": resolved_view,
                "flipped": value,
                "changed": changed,
                "echo": not persist,
            },
        )
        return value

    def restore_e_flipped(
        self, flipped: Any, page_id: Optional[str] = None, *, view_id: Optional[str] = None
    ) -> bool:
        """静默恢复控件状态（不发页面写回）。"""
        return self.set_e_flipped(flipped, page_id=page_id, view_id=view_id, persist=False)

    # ------------------------------------------------------------------ 三态显示平滑（display_smoothing）
    def _display_smoothing_from_page(self, key: str) -> Optional[str]:
        if not key:
            return None
        page = self._workspace_page(key)
        provenance = getattr(page, "provenance", None) if page is not None else None
        params = provenance.get("params") if isinstance(provenance, Mapping) else None
        if isinstance(params, Mapping) and DISPLAY_SMOOTHING_KEY in params:
            return normalize_display_smoothing(params.get(DISPLAY_SMOOTHING_KEY))
        return None

    def display_smoothing(
        self, page_id: Optional[str] = None, *, view_id: Optional[str] = None
    ) -> str:
        """当前（或指定）页面的三态显示平滑模式（off / soft / smooth）。"""
        self._guard()
        key = self._resolve_flip_page_key(page_id, view_id)
        with self._lock:
            cached = self._smoothing.get(key)
        if cached is not None:
            return normalize_display_smoothing(cached)
        from_page = self._display_smoothing_from_page(key)
        if from_page is not None:
            with self._lock:
                self._smoothing[key] = from_page
            return from_page
        return SMOOTHING_OFF

    def set_display_smoothing(
        self,
        mode: Any,
        page_id: Optional[str] = None,
        *,
        view_id: Optional[str] = None,
        persist: bool = True,
    ) -> str:
        """写入页面参数 ``display_smoothing``（纯显示视效，不改动数据源或触发重算）。"""
        self._guard()
        value = normalize_display_smoothing(mode)
        key = self._resolve_flip_page_key(page_id, view_id)
        with self._lock:
            changed = self._smoothing.get(key, SMOOTHING_OFF) != value
            if key:
                self._smoothing[key] = value
        resolved_view = str(view_id or "")
        if persist and key:
            self._write_page_params(
                key,
                {DISPLAY_SMOOTHING_KEY: value},
                view_id=resolved_view or None,
                cause=DISPLAY_SMOOTHING_KEY,
                display_only=True,
            )
        self._notify(
            "display_smoothing_changed",
            {
                "page_id": key,
                "view_id": resolved_view,
                "mode": value,
                "changed": changed,
                "echo": not persist,
            },
        )
        return value

    def cycle_display_smoothing(
        self, page_id: Optional[str] = None, *, view_id: Optional[str] = None
    ) -> str:
        """按 关闭 → 柔和 → 平滑 → 关闭 切换当前页面的显示平滑视效。"""
        current = self.display_smoothing(page_id=page_id, view_id=view_id)
        return self.set_display_smoothing(
            next_display_smoothing(current), page_id=page_id, view_id=view_id
        )

    def restore_rotation(self, view_id: Optional[str], angle: Any) -> float:
        """静默恢复旋转控件角度（不发页面写回与预览请求）。"""
        self._guard()
        controller = self.rotation(view_id)
        value = controller.commit(angle)
        self._cancel_rotation_preview(controller.view_id)
        self._notify(
            "rotation_changed",
            {
                "view_id": controller.view_id,
                "angle": value,
                "previewing": False,
                "epoch": controller.epoch,
                "echo": True,
            },
        )
        return value

    # ------------------------------------------------------------------ 旋转守卫与预览合并
    def rotation(self, view_id: Optional[str] = None) -> RotationController:
        self._guard()
        key = str(view_id or "")
        with self._lock:
            controller = self._rotations.get(key)
            if controller is None:
                controller = RotationController(key)
                self._rotations[key] = controller
            return controller

    @staticmethod
    def _coerce_drawing_ratio(raw: Any) -> Optional[DrawingRatio]:
        """只接受真正的绘制比例；服务代理拒绝回执不算比例。"""
        if isinstance(raw, DrawingRatio):
            return raw
        if isinstance(raw, Mapping):
            if raw.get("ok") is False or "code" in raw and "x" not in raw:
                return None
            if any(key in raw for key in ("x", "y", "e")):
                try:
                    return DrawingRatio.from_mapping(raw)
                except Exception:
                    return None
        return None

    def note_rotation_availability(
        self,
        view_id: Optional[str],
        allowed: bool,
        *,
        source_id: Optional[str] = None,
    ) -> None:
        """记录旋转控件当前可用状态；用于冻结契约未授权比例读取时的同源回退。"""
        value = bool(allowed)
        with self._lock:
            vid = str(view_id or "")
            if vid:
                self._rotation_availability["view:" + vid] = value
            page_id = str(self._page_id_for_view(view_id) or "")
            if page_id:
                self._rotation_availability["page:" + page_id] = value
            sid = str(source_id or "")
            if not sid and page_id:
                page = self._workspace_page(page_id)
                sid = str(getattr(page, "source_id", None) or "") if page is not None else ""
            if sid:
                self._rotation_availability["source:" + sid] = value

    def rotation_availability(self, view_id: Optional[str] = None) -> Optional[bool]:
        """最近一次已知的旋转可用性（无记录返回 None）。"""
        with self._lock:
            keys = []
            vid = str(view_id or "")
            if vid:
                keys.append("view:" + vid)
            page_id = str(self._page_id_for_view(view_id) or "")
            if page_id:
                keys.append("page:" + page_id)
                page = self._workspace_page(page_id)
                sid = str(getattr(page, "source_id", None) or "") if page is not None else ""
                if sid:
                    keys.append("source:" + sid)
            for key in keys:
                if key in self._rotation_availability:
                    return bool(self._rotation_availability[key])
        return None

    def rotation_allowed(self, view_id: Optional[str] = None) -> bool:
        """1.x 比例守卫：X/Y 单位不同或绘制比例不等时拒绝旋转。

        数据服务契约（``IDataService``）一旦声明 drawing_ratio，服务代理会放行
        并始终按真实比例判定；在此之前代理回执被识别为非比例，改用数据插件公开
        同步到旋转控件的可用性缓存，确保与 UI 禁用状态一致。
        """

        self._guard()
        page_id = self._page_id_for_view(view_id)
        page = self._workspace_page(page_id) if page_id else None
        source_id = getattr(page, "source_id", None) if page is not None else None
        if not source_id:
            return True
        data = self._service(CORE_DATA)
        units: Dict[str, str] = {}
        if data is not None:
            try:
                axes = tuple(data.list_axes(str(source_id)) or ())
                units = {
                    str(getattr(axis, "role", "") or "").strip().upper(): str(
                        getattr(axis, "unit", "") or ""
                    )
                    for axis in axes
                }
            except Exception:
                units = {}
        ratio = None
        if data is not None:
            getter = getattr(data, "drawing_ratio", None)
            if callable(getter):
                try:
                    ratio = self._coerce_drawing_ratio(getter(str(source_id)))
                except Exception:
                    ratio = None
        if ratio is None:
            cached = self.rotation_availability(view_id)
            if cached is not None:
                return cached
            # 比例读不到时仍按单位守卫（默认比例不限制同单位轴）。
            ratio = DrawingRatio()
        allowed = bool(rotation_allowed(units, ratio))
        self.note_rotation_availability(view_id, allowed, source_id=source_id)
        return allowed

    def set_preview_scheduler(
        self,
        scheduler: Optional[Callable[[int, Callable[[], None]], Any]],
        *,
        delay_ms: Optional[int] = None,
    ) -> None:
        """注入预览派发器（Qt 定时器或测试用的手动时钟）；None 立即派发。"""

        with self._lock:
            self._preview_scheduler = scheduler if callable(scheduler) else None
            if delay_ms is not None:
                self._preview_delay_ms = max(1, int(delay_ms))

    def rotation_preview_stats(self) -> Dict[str, int]:
        """旋转预览合并计数插桩：派发 / 合并 / 取消 / 拒绝。"""

        with self._lock:
            return {
                "dispatched": int(self._rotation_preview_dispatches),
                "coalesced": int(self._rotation_preview_coalesced),
                "cancelled": int(self._rotation_preview_cancelled),
                "rejected": int(self._rotation_rejected),
            }

    def _cancel_rotation_preview(self, view_id: str) -> None:
        with self._lock:
            if self._pending_rotation_previews.pop(view_id, None) is not None:
                self._rotation_preview_cancelled += 1

    def _reject_rotation(self, controller: RotationController) -> None:
        controller.commit(0.0)
        self._cancel_rotation_preview(controller.view_id)
        with self._lock:
            self._rotation_rejected += 1
        self._notify("rotation_rejected", {"view_id": controller.view_id, "angle": 0.0})
        self._notify(
            "rotation_changed",
            {
                "view_id": controller.view_id,
                "angle": 0.0,
                "previewing": False,
                "epoch": controller.epoch,
                "rejected": True,
            },
        )

    def _schedule_rotation_preview(self, view_id: str, angle: float) -> None:
        if self._closed:
            return
        with self._lock:
            if view_id in self._pending_rotation_previews:
                self._rotation_preview_coalesced += 1
            self._pending_rotation_previews[view_id] = float(angle)
            if self._preview_scheduled:
                return
            self._preview_scheduled = True
            scheduler = self._preview_scheduler
            delay_ms = int(self._preview_delay_ms)
        if scheduler is None:
            self._flush_rotation_previews()
            return
        try:
            scheduler(delay_ms, self._flush_rotation_previews)
        except Exception:
            with self._lock:
                self._preview_scheduled = False
            self._flush_rotation_previews()

    def _flush_rotation_previews(self) -> None:
        with self._lock:
            self._preview_scheduled = False
            if self._closed:
                self._pending_rotation_previews.clear()
                return
            pending = dict(self._pending_rotation_previews)
            self._pending_rotation_previews.clear()
            self._rotation_preview_dispatches += len(pending)
        for view_id, angle in pending.items():
            if self._closed:
                return
            page_id = self._page_id_for_view(view_id)
            self._write_page_params(
                page_id,
                {"rotation_deg": float(angle)},
                view_id=view_id or None,
                quality="preview",
                cause="rotation_drag",
                display_only=False,
            )

    def preview_rotation(self, view_id: Optional[str], angle: Any) -> float:
        self._guard()
        controller = self.rotation(view_id)
        if not self.rotation_allowed(controller.view_id):
            self._reject_rotation(controller)
            return 0.0
        value = controller.preview(angle)
        self._notify(
            "rotation_changed",
            {"view_id": controller.view_id, "angle": value, "previewing": True, "epoch": controller.epoch},
        )
        self._schedule_rotation_preview(controller.view_id, value)
        return value

    def commit_rotation(self, view_id: Optional[str], angle: Any) -> Optional[RotationRequest]:
        self._guard()
        controller = self.rotation(view_id)
        if not self.rotation_allowed(controller.view_id):
            self._reject_rotation(controller)
            return None
        value = controller.commit(angle)
        request = controller.issue_request()
        self._cancel_rotation_preview(controller.view_id)
        page_id = self._page_id_for_view(controller.view_id)
        self._write_page_params(
            page_id,
            {"rotation_deg": float(value)},
            view_id=controller.view_id or None,
            quality="exact",
            cause="rotation_commit",
            display_only=False,
        )
        self._notify(
            "rotation_changed",
            {
                "view_id": controller.view_id,
                "angle": value,
                "previewing": False,
                "epoch": controller.epoch,
                "request_token": request.token,
            },
        )
        return request

    def accept_rotation_result(
        self, view_id: Optional[str], request: RotationRequest, angle: Optional[Any] = None
    ) -> bool:
        self._guard()
        controller = self.rotation(view_id)
        accepted = controller.accept_result(request, angle)
        if accepted:
            page_id = self._page_id_for_view(controller.view_id)
            self._write_page_params(
                page_id,
                {"rotation_deg": float(controller.applied_angle)},
                view_id=controller.view_id or None,
                quality="exact",
                cause="rotation_commit",
                display_only=False,
            )
        self._notify(
            "rotation_applied" if accepted else "rotation_stale_ignored",
            {
                "view_id": controller.view_id,
                "request_token": getattr(request, "token", -1),
                "applied_angle": controller.applied_angle,
                "applied_revision": controller.applied_revision,
            },
        )
        return accepted

    # ------------------------------------------------------------------ 区间缓存
    @staticmethod
    def time_space(coords: Any, *, label: str = "时间", unit: str = "fs", source: str = "index", key: str = "delay") -> AxisSpace:
        return AxisSpace(
            str(key),
            np.asarray(coords, dtype=np.float64),
            label=str(label),
            unit=str(unit),
            source=str(source),
        )

    def cache_interval(self, page_id: Optional[str], kind: str, space: AxisSpace, interval: AxisInterval) -> None:
        """只缓存底栏区间用于回显/切页恢复，不写页面参数、不触发刷新。"""

        self._guard()
        key = (self._page_key(page_id), str(kind or "axis"))
        record = {
            "space_key": str(getattr(space, "key", "")),
            "state": copy.deepcopy(interval.as_dict()),
        }
        with self._lock:
            self._intervals[key] = record
        self._notify(
            "interval_changed",
            {"page_id": key[0], "kind": key[1], "state": copy.deepcopy(record)},
        )

    def remember_interval(self, page_id: Optional[str], kind: str, space: AxisSpace, interval: AxisInterval) -> None:
        """兼容入口：缓存并直接写回页面参数（time_interval 统一为映射 schema）。

        底栏控件的写回由 IntervalBinder 单一负责（控件只调 cache_interval）；本方法
        保留给直接 API 调用方，且只写一种 time_interval 格式（interval.as_dict()）。
        """

        self._guard()
        self.cache_interval(page_id, kind, space, interval)
        key = (self._page_key(page_id), str(kind or "axis"))
        updates: Dict[str, Any] = {}
        try:
            coords = np.asarray(getattr(space, "coords", ()), dtype=np.float64).reshape(-1)
            low_index, up_index = interval.to_indices(coords)
            low_index = int(max(0, min(coords.size - 1, int(low_index)))) if coords.size else int(low_index)
            up_index = int(max(0, min(coords.size - 1, int(up_index)))) if coords.size else int(up_index)
            mid_index = int(np.clip(nearest_index(coords, interval.center), min(low_index, up_index), max(low_index, up_index))) if coords.size else 0
            if key[1] == "time":
                updates = {
                    "time_interval": copy.deepcopy(interval.as_dict()),
                    "time_range": [int(min(low_index, up_index)), int(max(low_index, up_index))],
                    "frame_index": None,
                }
            else:
                updates = {
                    "axis_interval": copy.deepcopy(interval.as_dict()),
                    "axis_key": str(getattr(space, "key", "") or ""),
                    "low": int(low_index),
                    "up": int(up_index),
                    "mid": int(mid_index),
                    "locked": bool(interval.locked),
                }
        except Exception:
            updates = {}
        if updates:
            self._write_page_params(
                key[0],
                updates,
                quality="exact",
                cause="timeline_commit" if key[1] == "time" else "axis_interval",
                display_only=False,
            )

    def restore_interval(self, page_id: Optional[str], kind: str, space: AxisSpace) -> Optional[AxisInterval]:
        self._guard()
        key = (self._page_key(page_id), str(kind or "axis"))
        with self._lock:
            record = self._intervals.get(key)
            if not isinstance(record, Mapping):
                return None
            state = record.get("state")
        if not isinstance(state, Mapping):
            return None
        try:
            interval = AxisInterval.from_dict(state, default_axis_key=str(getattr(space, "key", "")))
        except Exception:
            return None
        if interval is None:
            return None
        interval.set_bounds(space.minimum, space.maximum)
        return interval


__all__ = [
    "DEFAULT_COLORMAP",
    "DEFAULT_CAMERA_AZIMUTH",
    "DEFAULT_CAMERA_ELEVATION",
    "DEFAULT_CAMERA_ROLL",
    "DEFAULT_CAMERA_DISTANCE",
    "EXTERNAL_STYLE_SYNC_TOPIC",
    "EXTERNAL_TARGET_WRITABLE",
    "ExternalDisplayTarget",
    "RotationRequest",
    "RotationController",
    "default_camera_pose",
    "normalize_camera_pose",
    "DisplayControlsService",
]
