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

from bandscope.contracts.errors import StalePluginInstanceError
from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.core.axis_interval import AxisInterval, AxisSpace, nearest_index
from bandscope.core.display_target import DisplayTarget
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
    INDEPENDENT_MODE,
    new_display_style,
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

    def __init__(self, ctx: Any = None, *, plugin_id: str = "builtin.display_controls") -> None:
        self._ctx = ctx
        self._plugin_id = str(plugin_id or "builtin.display_controls")
        self._lock = threading.RLock()
        self._closed = False
        self._listeners: List[Listener] = []
        self._styles: Dict[str, Dict[str, Any]] = {}
        self._colormaps: Dict[str, str] = {}
        self._camera_poses: Dict[str, Dict[str, float]] = {}
        self._rotations: Dict[str, RotationController] = {}
        self._intervals: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._bars: Dict[str, List[Any]] = {}
        self._interval_binder: Any = None
        self._param_write_depth = 0
        self._active_view_id: Optional[str] = None
        self._active_page_id: Optional[str] = None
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
            self._camera_poses.clear()
            self._rotations.clear()
            self._intervals.clear()
            self._bars.clear()
            self._external_targets.clear()
            self._interval_binder = None
            self._param_write_depth = 0
            self._active_view_id = None
            self._active_page_id = None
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

    def _write_page_params(
        self,
        page_id: Optional[str],
        params: Mapping[str, Any],
        *,
        view_id: Optional[str] = None,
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
            views = []
            if view_id:
                views.append(str(view_id))
            for vid in self._view_ids_for_page(resolved_page):
                if vid not in views:
                    views.append(vid)
            canvas = self._service(CORE_CANVAS)
            refresher = getattr(canvas, "refresh_view", None) if canvas is not None else None
            if callable(refresher):
                for vid in views:
                    try:
                        refresher(vid)
                    except Exception:
                        pass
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
        pose = params.get("camera_pose", params.get("camera"))
        if isinstance(pose, Mapping):
            vkey = str(view_id or "")
            with self._lock:
                base = self._camera_poses.get(vkey, default_camera_pose())
                self._camera_poses[vkey] = normalize_camera_pose(pose, base=base)
        if "rotation_deg" in params and params.get("rotation_deg") is not None:
            vkey = str(view_id or "")
            try:
                value = float(params.get("rotation_deg"))
            except (TypeError, ValueError):
                return
            with self._lock:
                controller = self._rotations.get(vkey)
                if controller is None:
                    controller = RotationController(vkey)
                    self._rotations[vkey] = controller
                controller.commit(value)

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
            self._write_page_params(key, dict(params))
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

    def set_display_style(self, page_id: Optional[str], style: Any) -> Dict[str, Any]:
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
                return self._target_write(key, target, updates)
            return self.display_style(key)
        if not style.get("display_mode") == INDEPENDENT_MODE:
            canonical = with_display_mode(dict(style), INDEPENDENT_MODE)
        else:
            canonical = dict(style)
        canonical = resolved_display_style(canonical)
        with self._lock:
            self._styles[key] = copy.deepcopy(canonical)
        self._write_page_params(key, {"display_style": copy.deepcopy(canonical)})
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
                return self._target_write(key, target, updates)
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
        return self.set_display_style(page_id, style)

    def set_levels(self, page_id: Optional[str], low: Any, gray: Any, high: Any) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            levels=(float(low), float(gray), float(high)),
        )

    def set_colormap_range(self, page_id: Optional[str], low: Any, high: Any) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            colormap_range=(float(low), float(high)),
        )

    def set_opacity_points(
        self,
        page_id: Optional[str],
        points: Any,
        *,
        interpolation: Optional[str] = None,
        segments: Optional[Any] = None,
    ) -> Dict[str, Any]:
        return self.update_display_style(
            page_id,
            opacity_points=points,
            opacity_interpolation=interpolation,
            opacity_segments=segments,
        )

    def set_opacity_interpolation(self, page_id: Optional[str], interpolation: Any) -> Dict[str, Any]:
        return self.update_display_style(page_id, opacity_interpolation=str(interpolation))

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

    def set_colormap(self, page_id: Optional[str], name: Any) -> str:
        self._guard()
        key = self._page_key(page_id)
        value = str(name or "").strip() or DEFAULT_COLORMAP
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
            self._write_page_params(key, {"colormap": value})
            self._notify(
                "style_changed",
                {"page_id": key, "colormap": value, "echo": True},
            )
            return value
        target = self._display_target(key)
        if target is not None and target.editable and target.supports("colormap"):
            with self._lock:
                self._colormaps[key] = value
            self._target_write(key, target, {"colormap": value})
            return value
        with self._lock:
            self._colormaps[key] = value
        self._write_page_params(key, {"colormap": value})
        self._notify("style_changed", {"page_id": key, "colormap": value})
        return value

    # ------------------------------------------------------------------ 累计直方图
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

    # ------------------------------------------------------------------ 旋转守卫
    def rotation(self, view_id: Optional[str] = None) -> RotationController:
        self._guard()
        key = str(view_id or "")
        with self._lock:
            controller = self._rotations.get(key)
            if controller is None:
                controller = RotationController(key)
                self._rotations[key] = controller
            return controller

    def preview_rotation(self, view_id: Optional[str], angle: Any) -> float:
        self._guard()
        controller = self.rotation(view_id)
        value = controller.preview(angle)
        page_id = self._page_id_for_view(controller.view_id)
        self._write_page_params(
            page_id, {"rotation_deg": float(value)}, view_id=controller.view_id or None
        )
        self._notify(
            "rotation_changed",
            {"view_id": controller.view_id, "angle": value, "previewing": True, "epoch": controller.epoch},
        )
        return value

    def commit_rotation(self, view_id: Optional[str], angle: Any) -> RotationRequest:
        self._guard()
        controller = self.rotation(view_id)
        value = controller.commit(angle)
        request = controller.issue_request()
        page_id = self._page_id_for_view(controller.view_id)
        self._write_page_params(
            page_id, {"rotation_deg": float(value)}, view_id=controller.view_id or None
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

    def remember_interval(self, page_id: Optional[str], kind: str, space: AxisSpace, interval: AxisInterval) -> None:
        self._guard()
        key = (self._page_key(page_id), str(kind or "axis"))
        with self._lock:
            self._intervals[key] = {
                "space_key": str(getattr(space, "key", "")),
                "state": copy.deepcopy(interval.as_dict()),
            }
        self._notify(
            "interval_changed",
            {"page_id": key[0], "kind": key[1], "state": copy.deepcopy(self._intervals[key])},
        )
        updates: Dict[str, Any] = {}
        try:
            coords = np.asarray(getattr(space, "coords", ()), dtype=np.float64).reshape(-1)
            low_index, up_index = interval.to_indices(coords)
            low_index = int(max(0, min(coords.size - 1, int(low_index)))) if coords.size else int(low_index)
            up_index = int(max(0, min(coords.size - 1, int(up_index)))) if coords.size else int(up_index)
            mid_index = int(np.clip(nearest_index(coords, interval.center), min(low_index, up_index), max(low_index, up_index))) if coords.size else 0
            if key[1] == "time":
                updates = {
                    "time_interval": [float(interval.low), float(interval.up)],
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
            self._write_page_params(key[0], updates)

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
