# -*- coding: utf-8 -*-
"""「体素蜂群入场」2.0 插件入口。

* 订阅 ``canvas.volume_loaded`` / ``canvas.volume_transition`` /
  ``canvas.volume_migration`` 事件；
* 经 ``core.canvas.acquire_overlay_layer`` 获取 3D 声明式叠加层（不传
  ``owner_plugin_id``，归属由调用方上下文决定），提交 ``ParticleCloud3D`` 粒子帧与
  逐体素 alpha 揭示通道；
* 参数是插件级设置，经 ``ext.settings_pages`` 贡献设置页并写入
  ``ctx.settings_store()``；停用/重载时停止时钟并释放全部叠加层句柄；
* 只读输入，不改动原始强度数组。
"""
from __future__ import annotations

import re
import time
import weakref
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np
from PyQt5.QtCore import QCoreApplication, QObject, QTimer
from PyQt5.QtWidgets import QWidget

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.canvas import OverlayStyle, ParticleCloud3D
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_CANVAS_VOLUME_LOADED,
    EVENT_CANVAS_VOLUME_MIGRATION,
    EVENT_CANVAS_VOLUME_TRANSITION,
    EVENT_DATA_SOURCE_UNLOADED,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EXT_AGENT_TOOLS,
    EXT_SETTINGS_PAGES,
)
from bandscope.contracts.ui import SettingsPageSpec
from bandscope.ui.plugin_text import PluginText

from .settings_page import SETTINGS_PAGE_ID, SwarmSettingsPage
from .swarm import (
    INTRO_SHAPE_CUBE,
    SwarmParams,
    SwarmSource,
    build_exit,
    build_migrate_in,
    build_migrate_out,
    build_swarm,
    exit_frame,
    migrate_in_frame,
    migrate_out_frame,
    swarm_frame,
)

PLUGIN_ID = "voxel_swarm_intro"
PLUGIN_VERSION = "2.0.2"
COMMAND_SET_PARAMS = "voxel_swarm_intro:set_params"
COMMAND_CLEAR = "voxel_swarm_intro:clear_overlays"
LAYER_Z_ORDER = 80
_PARTICLE_FADE_SPAN = 0.12

_RUNTIMES: Dict[str, "VoxelSwarmRuntime"] = {}


def _runtime_for(ctx: Any) -> Optional["VoxelSwarmRuntime"]:
    token = str(getattr(ctx, "instance_token", "") or "")
    runtime = _RUNTIMES.get(token)
    if runtime is not None:
        return runtime
    plugin_id = str(getattr(ctx, "plugin_id", "") or "")
    for candidate in _RUNTIMES.values():
        if candidate.plugin_id == plugin_id:
            return candidate
    return None


def create_swarm_settings_page(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    parent_widget = parent if isinstance(parent, QWidget) else None
    runtime = _runtime_for(ctx)
    page = SwarmSettingsPage(parent_widget, runtime)
    if runtime is not None:
        try:
            page.panel.set_params(runtime.params)
        except Exception:
            pass
    return page


def _at_least_tuple3(value: Any, default: Tuple[float, float, float]) -> Tuple[float, float, float]:
    try:
        items = list(value)
    except TypeError:
        return default
    if len(items) != 3:
        return default
    try:
        return tuple(float(v) for v in items)  # type: ignore[return-value]
    except (TypeError, ValueError):
        return default


def _shape_tuple(value: Any, default: Tuple[int, int, int]) -> Tuple[int, int, int]:
    try:
        items = list(value)
    except TypeError:
        return default
    if len(items) != 3:
        return default
    try:
        return tuple(max(1, int(v)) for v in items)  # type: ignore[return-value]
    except (TypeError, ValueError):
        return default


def _downsample_targets(
    targets: np.ndarray,
    weights: np.ndarray,
    limit: Optional[int],
) -> Tuple[np.ndarray, np.ndarray]:
    """按设置粒子数对载荷目标体素做确定性均匀下采样（保留原顺序与对应权重）。"""
    count = int(targets.shape[0])
    try:
        limit_value = int(limit) if limit is not None else 0
    except (TypeError, ValueError):
        limit_value = 0
    if limit_value <= 0 or count <= limit_value:
        return targets, weights
    indices = np.rint(
        np.linspace(0, count - 1, num=limit_value, dtype=np.float64)
    ).astype(np.int64)
    indices = np.unique(np.clip(indices, 0, count - 1))
    return (
        np.ascontiguousarray(targets[indices]),
        np.ascontiguousarray(weights[indices]),
    )


def build_source_from_payload(
    payload: Mapping[str, Any],
    *,
    kind: str,
    plugin_id: str,
    view_id: str = "",
    point_limit: Optional[int] = None,
) -> Optional[SwarmSource]:
    """从事件载荷解析只读来源；缺少目标体素时返回 None（不抛异常）。"""
    body = payload if isinstance(payload, Mapping) else {}
    inner = body.get("source") if isinstance(body.get("source"), Mapping) else body
    payload_map: Dict[str, Any] = dict(body)
    payload_map.update(dict(inner))
    targets_raw = payload_map.get("targets")
    if targets_raw is None:
        return None
    try:
        targets = np.ascontiguousarray(np.asarray(targets_raw, dtype=np.float32))
    except (TypeError, ValueError):
        return None
    if targets.ndim != 2 or targets.shape[1] != 3 or targets.shape[0] == 0 or not np.all(np.isfinite(targets)):
        return None
    count = int(targets.shape[0])
    weights_raw = payload_map.get("weights")
    if weights_raw is None:
        weights = np.zeros(count, dtype=np.float32)
    else:
        try:
            weights = np.ascontiguousarray(np.asarray(weights_raw, dtype=np.float32).reshape(-1))
        except (TypeError, ValueError):
            return None
        if weights.size != count or not np.all(np.isfinite(weights)):
            return None
    if point_limit is not None:
        targets, weights = _downsample_targets(targets, weights, point_limit)
        count = int(targets.shape[0])
    shape = _shape_tuple(payload_map.get("shape"), (32, 32, 32))
    full_shape = _shape_tuple(payload_map.get("full_shape"), shape)
    spacing = _at_least_tuple3(payload_map.get("spacing"), (1.0, 1.0, 1.0))
    origin = _at_least_tuple3(payload_map.get("origin"), (0.0, 0.0, 0.0))
    flow_direction = payload_map.get("flow_direction")
    if flow_direction is not None:
        flow_direction = _at_least_tuple3(flow_direction, (1.0, 0.0, 0.0))
    try:
        flow_distance = float(payload_map.get("flow_distance") or 0.0)
    except (TypeError, ValueError):
        flow_distance = 0.0
    phase_raw = payload_map.get("flow_phase")
    flow_phase = (0.0, 1.0)
    if isinstance(phase_raw, (list, tuple)) and len(phase_raw) == 2:
        try:
            flow_phase = (float(phase_raw[0]), float(phase_raw[1]))
        except (TypeError, ValueError):
            flow_phase = (0.0, 1.0)
    source_id = str(payload_map.get("source_id") or "")
    page_id = str(payload_map.get("page_id") or "")
    token = str(
        payload_map.get("source_token")
        or payload_map.get("token")
        or f"{kind}:{view_id}:{source_id}:{page_id}"
    )
    return SwarmSource(
        plugin_id=plugin_id,
        source_token=token,
        page_id=page_id,
        page_title=str(payload_map.get("page_title") or ""),
        full_shape=full_shape,
        shape=shape,
        spacing=spacing,
        origin=origin,
        targets=targets,
        weights=weights,
        kind=kind,
        flow_direction=flow_direction,
        flow_distance=flow_distance,
        flow_phase=flow_phase,
    )


def _token_slug(token: str) -> str:
    text = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(token or ""))[:48]
    return text or "run"


def _frame_alpha(points: Any, kind: str, progress: float, count: int) -> np.ndarray:
    raw_alpha = getattr(points, "alpha", None)
    if raw_alpha is not None:
        try:
            array = np.asarray(raw_alpha, dtype=np.float32).reshape(-1)
            if array.size == count:
                return np.clip(array, 0.0, 1.0)
        except (TypeError, ValueError):
            pass
    if kind in ("intro", "enter", "migrate_in"):
        landing = getattr(points, "landing", None)
        if landing is not None:
            try:
                values = np.asarray(landing, dtype=np.float64).reshape(-1)
            except (TypeError, ValueError):
                values = None
            if values is not None and values.size == count:
                p = float(np.clip(progress, 0.0, 1.0))
                alpha = np.where(
                    p <= values,
                    1.0,
                    np.clip(1.0 - (p - values) / _PARTICLE_FADE_SPAN, 0.0, 1.0),
                )
                return alpha.astype(np.float32)
    return np.ones(count, dtype=np.float32)


@dataclass
class _SwarmRun:
    view_id: str
    layer_id: str
    kind: str
    token: str
    duration: float
    state: Any
    layer: Any
    frame_func: Any
    landing: Optional[np.ndarray]
    page_id: str = ""
    source_id: str = ""
    progress: float = 0.0
    frame_count: int = 0

    @property
    def key(self) -> Tuple[str, str]:
        return (self.view_id, self.kind)


class VoxelSwarmRuntime:
    """事件到粒子帧的运行时：参数、活动运行与叠加层句柄归属。"""

    def __init__(
        self,
        ctx: PluginContext,
        *,
        shell: Any = None,
        workspace: Any = None,
        canvas: Any = None,
    ) -> None:
        self.ctx = ctx
        self.text = PluginText(ctx)
        self.plugin_id = str(getattr(ctx, "plugin_id", PLUGIN_ID))
        self.shell = shell
        self.workspace = workspace
        self.canvas = canvas
        self.params = SwarmParams()
        self.saved_params = SwarmParams()
        self._settings_pages: "weakref.WeakSet[Any]" = weakref.WeakSet()
        self._runs: Dict[Tuple[str, str], _SwarmRun] = {}
        self._timer: Optional[QTimer] = None
        self._last_tick = 0.0
        self._closed = False
        self.last_warning = ""
        self._load_params()
        self._sync_volume_event_point_limit()

    def _sync_volume_event_point_limit(self) -> None:
        """可选：请求画布按当前设置粒子数抽样（未实现的宿主自动跳过）。"""
        canvas = self.canvas
        if canvas is None:
            return
        try:
            setter = getattr(canvas, "set_volume_event_point_limit", None)
            if not callable(setter):
                return
            count = int(self.params.clamped().points)
            setter(self.plugin_id, count)
        except Exception:
            pass

    def _clear_volume_event_point_limit(self) -> None:
        canvas = self.canvas
        if canvas is None:
            return
        try:
            clearer = getattr(canvas, "clear_volume_event_point_limit", None)
            if not callable(clearer):
                return
            clearer(self.plugin_id)
        except Exception:
            pass

    def _load_params(self) -> None:
        try:
            stored = self.ctx.settings_store().get("params")
        except Exception:
            stored = None
        if isinstance(stored, Mapping):
            loaded = SwarmParams.from_state(stored)
            self.params = loaded
            self.saved_params = SwarmParams.from_state(loaded.to_state())

    def register_settings_page(self, page: Any) -> None:
        if not self._closed:
            self._settings_pages.add(page)

    def unregister_settings_page(self, page: Any) -> None:
        self._settings_pages.discard(page)

    @property
    def active_runs(self) -> tuple:
        return tuple(self._runs.values())

    def run_summaries(self) -> list:
        return [
            {
                "view_id": run.view_id,
                "layer_id": run.layer_id,
                "kind": run.kind,
                "token": run.token,
                "progress": float(run.progress),
                "duration": float(run.duration),
                "frame_count": int(run.frame_count),
                "point_count": int(run.state.targets.shape[0]),
            }
            for run in self._runs.values()
        ]

    # ------------------------------------------------------------------ 参数
    def update_params(self, params: Any, *, persist: bool = True) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        candidate = params.clamped() if isinstance(params, SwarmParams) else SwarmParams.from_state(params)
        previous = self.params.to_state()
        changed = candidate.to_state() != previous
        self.params = candidate
        self._sync_volume_event_point_limit()
        if persist:
            # 只有显式「保存为新建默认值」/ Agent 命令才落盘为插件级新建默认值。
            # 保存基线必须是独立副本，面板继续编辑草稿时不能连带改写它。
            self.saved_params = SwarmParams.from_state(candidate.to_state())
            try:
                self.ctx.settings_store().set("params", candidate.to_state())
            except Exception:
                pass
        if changed:
            self.clear_runs()
        for page in list(self._settings_pages):
            try:
                page.panel.set_params(candidate)
            except Exception:
                pass
        return {"ok": True, "code": "ok", "params": candidate.to_state()}

    def revert_to_saved(self) -> Dict[str, Any]:
        """丢弃未保存的草稿，回到上次「保存为新建默认值」的参数（G6-085）。"""
        if self._closed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        if self.params.to_state() == self.saved_params.to_state():
            return {"ok": True, "code": "ok", "params": self.saved_params.to_state()}
        return self.update_params(self.saved_params, persist=False)

    def set_params_from_payload(self, payload: Any) -> Dict[str, Any]:
        if isinstance(payload, Mapping) and isinstance(payload.get("params"), Mapping):
            return self.update_params(payload.get("params"))
        return self.update_params(payload if isinstance(payload, Mapping) else {})

    # ------------------------------------------------------------------ 事件
    def handle_loaded(self, payload: Any = None) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        params = self.params.clamped()
        if not params.enabled:
            return
        self._start_run(payload, "intro", params, float(params.duration))

    def handle_transition(self, payload: Any = None) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        params = self.params.clamped()
        kind = str(payload.get("kind") or "enter").strip().lower()
        if kind == "exit":
            if not params.exit_enabled:
                return
            self._start_run(payload, "exit", params, float(params.exit_duration))
        elif kind == "enter":
            if not params.enabled:
                return
            self._start_run(payload, "enter", params, float(params.duration))
        else:
            return

    def handle_migration(self, payload: Any = None) -> None:
        if self._closed or not isinstance(payload, Mapping):
            return
        params = self.params.clamped()
        if not params.exit_enabled:
            return
        kind = str(payload.get("kind") or payload.get("direction") or "migrate_in").strip().lower()
        if kind not in ("migrate_out", "migrate_in"):
            return
        self._start_run(payload, kind, params, float(params.exit_duration))

    def _active_view_id(self) -> str:
        workspace = self.workspace
        if workspace is None:
            return ""
        try:
            view = workspace.active_view()
        except Exception:
            return ""
        return str(getattr(view, "view_id", "") or "")

    def _start_run(self, payload: Mapping[str, Any], kind: str, params: SwarmParams, duration: float) -> Optional[_SwarmRun]:
        canvas = self.canvas
        if canvas is None:
            return None
        view_id = str(payload.get("view_id") or "").strip()
        if not view_id:
            view_id = self._active_view_id()
        if not view_id:
            return None
        source = build_source_from_payload(
            payload,
            kind=kind,
            plugin_id=self.plugin_id,
            view_id=view_id,
            point_limit=int(params.clamped().points),
        )
        if source is None:
            self._warn("蜂群准备失败：事件载荷缺少可用的目标体素。")
            return None
        inner_source = payload.get("source") if isinstance(payload.get("source"), Mapping) else {}
        source_id = str(payload.get("source_id") or inner_source.get("source_id") or "")
        page_id = str(source.page_id or payload.get("page_id") or "")
        # 同一视图换数据源时立即停止旧源仍在播放的动画（G6-087）。
        if source_id:
            for other in list(self._runs.values()):
                if other.view_id != view_id:
                    continue
                if other.source_id and other.source_id != source_id:
                    self._finish_run(other, completed=False)
        try:
            if kind in ("intro", "enter"):
                state = build_swarm(source, params)
                frame_func = swarm_frame
                landing = state.targets
            elif kind == "exit":
                state = build_exit(source, params)
                frame_func = exit_frame
                landing = None
            elif kind == "migrate_out":
                state = build_migrate_out(source, params)
                frame_func = migrate_out_frame
                landing = None
            elif kind == "migrate_in":
                state = build_migrate_in(source, params)
                frame_func = migrate_in_frame
                landing = state.targets
            else:
                return None
        except Exception as exc:
            self._warn(f"蜂群准备失败：{exc}")
            return None
        token = str(source.source_token)
        # 同类效果以 (view_id, kind) 为单槽：新效果替换旧槽，不再按随机 token 叠加（G6-088）。
        layer_id = f"voxel_swarm_intro:{kind}"
        key = (view_id, kind)
        existing = self._runs.get(key)
        if existing is not None:
            self._finish_run(existing, completed=False)
        try:
            layer = canvas.acquire_overlay_layer(view_id, layer_id, z_order=LAYER_Z_ORDER)
        except Exception as exc:
            self._warn(f"获取叠加层失败：{exc}")
            return None
        if layer is None or not callable(getattr(layer, "set_items", None)):
            return None
        run = _SwarmRun(
            view_id=view_id,
            layer_id=layer_id,
            kind=kind,
            token=token,
            duration=max(float(duration), 1e-6),
            state=state,
            layer=layer,
            frame_func=frame_func,
            landing=landing,
            page_id=page_id,
            source_id=source_id,
        )
        self._runs[key] = run
        self._submit_frame(run, 0.0)
        if key not in self._runs:
            return None
        self._ensure_timer()
        return run

    def _frame_cloud(self, run: _SwarmRun, progress: float) -> Optional[ParticleCloud3D]:
        if self._closed or run.layer is None or self._runs.get(run.key) is not run:
            return None
        state_token = str(getattr(run.state, "source_token", "") or "")
        if state_token and run.token and state_token != run.token:
            # 帧归属校验：拒绝来自其它 source_token 的帧（G6-088）。
            return None
        points = run.frame_func(run.state, progress)
        positions = np.ascontiguousarray(np.asarray(points.positions, dtype=np.float32))
        if positions.ndim != 2 or positions.shape[1] != 3:
            return None
        count = int(positions.shape[0])
        alpha = _frame_alpha(points, run.kind, progress, count)
        scalars = getattr(points, "scalars", None)
        if scalars is not None:
            scalars = np.ascontiguousarray(np.asarray(scalars, dtype=np.float32).reshape(-1))
            if scalars.size != count:
                scalars = None
        landing = None
        if run.landing is not None:
            landing = np.ascontiguousarray(np.asarray(run.landing, dtype=np.float32))
            if landing.shape != positions.shape:
                landing = None
        shape = "cube" if str(getattr(points, "shape", INTRO_SHAPE_CUBE)) == INTRO_SHAPE_CUBE else "point"
        try:
            return ParticleCloud3D(
                id=f"voxel_swarm_intro:{run.kind}",
                positions=positions,
                landing=landing,
                scalars=scalars,
                alpha=alpha,
                size=float(getattr(points, "size", 1.0) or 1.0),
                shape=shape,
                style=OverlayStyle(
                    color="#ff8a00",
                    alpha=float(np.clip(float(getattr(points, "opacity", 1.0) or 1.0), 0.0, 1.0)),
                    z_order=LAYER_Z_ORDER,
                    label="voxel_swarm_intro",
                ),
            )
        except Exception as exc:
            self._warn(f"粒子帧构造失败：{exc}")
            return None

    def _submit_frame(self, run: _SwarmRun, progress: float) -> bool:
        if self._closed:
            return False
        if self._runs.get(run.key) is not run:
            return False
        cloud = self._frame_cloud(run, progress)
        if cloud is None:
            self._finish_run(run, completed=False)
            return False
        try:
            run.layer.set_items([cloud])
        except Exception as exc:
            self._warn(f"粒子帧提交失败：{exc}")
            self._finish_run(run, completed=False)
            return False
        run.progress = float(progress)
        run.frame_count += 1
        return True

    def _finish_run(self, run: _SwarmRun, *, completed: bool) -> None:
        self._runs.pop(run.key, None)
        layer = run.layer
        run.layer = None
        if layer is not None:
            try:
                layer.clear()
            except Exception:
                pass
            try:
                layer.release()
            except Exception:
                pass
        if not self._runs:
            self._stop_timer()

    def clear_runs(self) -> int:
        runs = list(self._runs.values())
        for run in runs:
            self._finish_run(run, completed=False)
        self._runs.clear()
        self._stop_timer()
        return len(runs)

    # ------------------------------------------------------------------ 生命周期事件
    def handle_source_changed(self, payload: Any = None) -> int:
        """切换数据源：取消不属于新激活数据源的全部在播动画（G6-087）。

        首次加载时画布先发布 volume_loaded 入场、随后工作区发布 source_changed；
        绑定到新激活数据源的运行必须保留，只取消仍属于旧数据源的动画。
        """
        if self._closed:
            return 0
        body = payload if isinstance(payload, Mapping) else {}
        new_source = str(body.get("source_id") or "")
        if not new_source:
            return self.clear_runs()
        removed = 0
        for run in list(self._runs.values()):
            if run.source_id and run.source_id == new_source:
                continue
            self._finish_run(run, completed=False)
            removed += 1
        return removed

    def handle_view_closed(self, payload: Any = None) -> int:
        """视图关闭：只清理该视图的动画，不把清理寄托在下一帧异常上（G6-089）。"""
        if self._closed:
            return 0
        body = payload if isinstance(payload, Mapping) else {}
        view_id = str(body.get("view_id") or body.get("view") or "")
        if not view_id:
            return self.clear_runs()
        removed = 0
        for run in list(self._runs.values()):
            if run.view_id == view_id:
                self._finish_run(run, completed=False)
                removed += 1
        return removed

    def handle_page_deleted(self, payload: Any = None) -> int:
        if self._closed:
            return 0
        body = payload if isinstance(payload, Mapping) else {}
        page_id = str(body.get("page_id") or "")
        if not page_id:
            return 0
        removed = 0
        for run in list(self._runs.values()):
            if run.page_id and run.page_id == page_id:
                self._finish_run(run, completed=False)
                removed += 1
        return removed

    def handle_data_source_unloaded(self, payload: Any = None) -> int:
        if self._closed:
            return 0
        body = payload if isinstance(payload, Mapping) else {}
        source_id = str(body.get("source_id") or "")
        if not source_id:
            return 0
        removed = 0
        for run in list(self._runs.values()):
            if run.source_id and run.source_id == source_id:
                self._finish_run(run, completed=False)
                removed += 1
        return removed

    # ------------------------------------------------------------------ 时钟
    def _ensure_timer(self) -> None:
        if self._timer is None:
            timer = QTimer()
            timer.setInterval(16)
            timer.timeout.connect(self._on_tick)
            self._timer = timer
        self._last_tick = time.monotonic()
        if QCoreApplication.instance() is not None and not self._timer.isActive():
            try:
                self._timer.start()
            except Exception:
                pass

    def _stop_timer(self) -> None:
        timer = self._timer
        if timer is not None:
            try:
                if timer.isActive():
                    timer.stop()
            except Exception:
                pass

    def _on_tick(self) -> None:
        if self._closed:
            return
        now = time.monotonic()
        delta = max(0.0, now - self._last_tick)
        self._last_tick = now
        self.step_animations(delta)

    def step_animations(self, delta: float) -> int:
        """推进全部活动运行；返回仍未结束的运行数量。"""
        if self._closed:
            return 0
        try:
            amount = float(delta)
        except (TypeError, ValueError):
            return len(self._runs)
        if amount <= 0.0:
            return len(self._runs)
        for run in list(self._runs.values()):
            duration = max(float(run.duration), 1e-6)
            progress = min(1.0, float(run.progress) + amount / duration)
            if progress >= 1.0 - 1e-9:
                self._finish_run(run, completed=True)
            else:
                self._submit_frame(run, progress)
        if not self._runs:
            self._stop_timer()
        return len(self._runs)

    def _warn(self, message: str) -> None:
        self.last_warning = str(message)
        logger = getattr(self.ctx, "logger", None)
        if logger is not None:
            try:
                logger.warning(message)
            except Exception:
                pass

    # ------------------------------------------------------------------ 状态
    def snapshot_state(self) -> Dict[str, Any]:
        return {"schema_version": 1, "params": self.params.to_state()}

    def restore_snapshot(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        raw = state.get("params") if isinstance(state.get("params"), Mapping) else state
        try:
            params = SwarmParams.from_state(raw)
        except Exception:
            return
        self.update_params(params, persist=False)
        for page in list(self._settings_pages):
            try:
                page.panel.set_params(self.params)
            except Exception:
                pass

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.text.close()
        self._clear_volume_event_point_limit()
        self.clear_runs()
        timer = self._timer
        self._timer = None
        if timer is not None:
            try:
                timer.timeout.disconnect(self._on_tick)
            except Exception:
                pass
            try:
                timer.stop()
                timer.deleteLater()
            except Exception:
                pass
        self._settings_pages.clear()


def make_agent_tools() -> tuple:
    return (
        AgentToolContribution(
            tool_id="voxel_swarm_intro:set_params",
            title="设置体素蜂群入场参数",
            description_plain="更新体素蜂群入场的总开关、时长、粒子数、磁力、旋进、散开范围、尺寸与退场开关。",
            command_id=COMMAND_SET_PARAMS,
            parameters_schema={
                "type": "object",
                "properties": {"params": {"type": "object", "description": "SwarmParams 字典"}},
                "required": [],
                "additionalProperties": True,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把体素蜂群粒子数调到 20000",),
        ),
        AgentToolContribution(
            tool_id="voxel_swarm_intro:clear_overlays",
            title="清除体素蜂群叠加层",
            description_plain="立即停止全部正在播放的体素蜂群入场 / 过渡 / 迁移叠加层。",
            command_id=COMMAND_CLEAR,
            parameters_schema={"type": "object", "properties": {}, "required": []},
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("清除当前体素蜂群动画",),
        ),
    )


class VoxelSwarmIntroPlugin(BandScopePlugin):
    """体素蜂群入场 2.0 插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[VoxelSwarmRuntime] = None
        self._commands: Dict[str, Any] = {}

    @property
    def runtime(self) -> Optional[VoxelSwarmRuntime]:
        return self._runtime

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        runtime = VoxelSwarmRuntime(
            ctx,
            shell=ctx.get_service(CORE_SHELL, required=False),
            workspace=ctx.get_service(CORE_WORKSPACE, required=False),
            canvas=ctx.get_service(CORE_CANVAS, required=False),
        )
        self._runtime = runtime
        _RUNTIMES[ctx.instance_token] = runtime
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id=SETTINGS_PAGE_ID,
                title="体素蜂群入场",
                category="anchor:settings.plugins",
                factory=create_swarm_settings_page,
                order=40.0,
            ),
        )
        for tool in make_agent_tools():
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        ctx.subscribe(EVENT_CANVAS_VOLUME_LOADED, runtime.handle_loaded)
        ctx.subscribe(EVENT_CANVAS_VOLUME_TRANSITION, runtime.handle_transition)
        ctx.subscribe(EVENT_CANVAS_VOLUME_MIGRATION, runtime.handle_migration)
        ctx.subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, runtime.handle_source_changed)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, runtime.handle_view_closed)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, runtime.handle_page_deleted)
        ctx.subscribe(EVENT_DATA_SOURCE_UNLOADED, runtime.handle_data_source_unloaded)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
        self._ensure_commands()

    def _on_kernel_event(self, _payload: Any = None) -> None:
        self._ensure_commands()

    def _ensure_commands(self) -> None:
        ctx = self._ctx
        runtime = self._runtime
        if ctx is None or runtime is None:
            return
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is None:
            return
        for disposable in list(self._commands.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._commands.clear()

        def _set_params(**kwargs):
            return runtime.set_params_from_payload(kwargs)

        def _clear(**_kwargs):
            return {"ok": True, "code": "ok", "cleared": runtime.clear_runs()}

        for command_id, title, handler in (
            (COMMAND_SET_PARAMS, "设置体素蜂群入场参数", _set_params),
            (COMMAND_CLEAR, "清除体素蜂群叠加层", _clear),
        ):
            try:
                disposable = shell.register_command(command_id, title, handler)
            except Exception:
                continue
            try:
                ctx.track(disposable)
            except Exception:
                pass
            self._commands[command_id] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._commands.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._commands.clear()
        runtime = self._runtime
        self._runtime = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            _RUNTIMES.pop(ctx.instance_token, None)
        if runtime is not None:
            runtime.close()

    def export_state(self) -> Optional[Dict[str, Any]]:
        runtime = self._runtime
        if runtime is None:
            return {"schema_version": 1, "params": SwarmParams().to_state()}
        return runtime.snapshot_state()

    def restore_state(self, state: Mapping[str, Any]) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.restore_snapshot(state)


__all__ = [
    "COMMAND_CLEAR",
    "COMMAND_SET_PARAMS",
    "VoxelSwarmIntroPlugin",
    "VoxelSwarmRuntime",
    "build_source_from_payload",
    "create_swarm_settings_page",
    "make_agent_tools",
];
