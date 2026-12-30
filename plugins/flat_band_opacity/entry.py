# -*- coding: utf-8 -*-
"""「平带增强」2.0 插件入口。

* 经 ``ui.slot`` 贡献右侧卡片（锚定 ``anchor:card.denoise`` after，``when=view_is_3d``）；
* 经 ``ext.volume_display_hooks`` 注册能量轴不透明度倍率钩子；
* 页面状态经 ``core.workspace.update_page_params`` 写回，显示刷新经 ``core.canvas.refresh_view``；
* 只调用冻结契约声明的服务方法，不改原始强度、色条与导出数值。
"""
from __future__ import annotations

import json
import weakref
from typing import Any, Dict, Mapping, Optional

import numpy as np
from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

#: 共享「记忆上次目录」文件对话框（与 1.x 版一致；`bandscope/ui/file_dialogs.py` 是保留的共享 UI 控件库）。
from bandscope.ui.file_dialogs import RememberingFileDialog as QFileDialog

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext, noop_disposable
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate
from bandscope.ui.plugin_text import PluginText
from bandscope.ui import theme

from .effect import EnergyAxisView, EffectState, SCHEMA_VERSION, multiplier_for, preset_unit_mismatch

PLUGIN_ID = "flat_band_opacity"
PLUGIN_VERSION = "2.0.2"
HOOK_ID = "flat_band_opacity.energy_opacity"
SLOT_ID = "flat_band_opacity:card"
PAGE_PARAM_KEY = "flat_band_opacity"
COMMAND_SET_STATE = "flat_band_opacity:set_state"
COMMAND_CLEAR = "flat_band_opacity:clear"
PRESET_FILTER = "平带增强预设 (*.json)"
LEVEL_INFO = "info"
LEVEL_WARNING = "warning"
#: 连续参数变更（拖动背景 / 滚轮微调）合并到同一次刷新（G6-060）。
REFRESH_COALESCE_MS = 30

_RUNTIMES: Dict[str, "FlatBandRuntime"] = {}


def create_flat_band_card(parent: Optional[QWidget], ctx: PluginContext) -> QWidget:
    """模块级卡片工厂：``sidebar.right.cards · after(anchor:card.denoise)``。"""
    parent_widget = parent if isinstance(parent, QWidget) else None
    runtime = _runtime_for(ctx)
    return FlatBandCard(parent_widget, runtime)


def _runtime_for(ctx: Any) -> Optional["FlatBandRuntime"]:
    token = str(getattr(ctx, "instance_token", "") or "")
    runtime = _RUNTIMES.get(token)
    if runtime is not None:
        return runtime
    plugin_id = str(getattr(ctx, "plugin_id", "") or "")
    for candidate in _RUNTIMES.values():
        if candidate.plugin_id == plugin_id:
            return candidate
    return None


class EnergyOpacityHook:
    """``ext.volume_display_hooks`` 贡献项：只读能量轴不透明度倍率。"""

    hook_id = HOOK_ID

    def __init__(self, runtime: "FlatBandRuntime", owner_plugin_id: str) -> None:
        self._runtime = runtime
        self.owner_plugin_id = str(owner_plugin_id)

    def energy_opacity_multiplier(self, energy_values, display_range, page_id=None, view_id=None):
        runtime = self._runtime
        if runtime is None:
            return None
        return runtime.multiplier_for(
            energy_values, display_range, page_id=page_id, view_id=view_id
        )

    def energy_opacity_multiplier_for(
        self, energy_values, display_range, *, page_id="", view_id="", axis=None
    ):
        runtime = self._runtime
        if runtime is None:
            return None
        return runtime.multiplier_for(
            energy_values,
            display_range,
            page_id=page_id or None,
            view_id=view_id or None,
            axis=axis,
        )


class FlatBandRuntime:
    """插件状态与资源归属：卡片、钩子与页面参数都经这里协调。"""

    def __init__(
        self,
        ctx: PluginContext,
        *,
        shell: Any = None,
        workspace: Any = None,
        canvas: Any = None,
        data: Any = None,
    ) -> None:
        self.ctx = ctx
        self.text = PluginText(ctx)
        self.plugin_id = str(getattr(ctx, "plugin_id", PLUGIN_ID))
        self.shell = shell
        self.workspace = workspace
        self.canvas = canvas
        self.data = data
        self.axis: Optional[EnergyAxisView] = None
        self._energy_values: Optional[np.ndarray] = None
        # 状态按页面隔离：page_id -> EffectState；None 用于无页面上下文的离屏场景。
        self._states: Dict[Optional[str], EffectState] = {}
        self._page_axes: Dict[str, np.ndarray] = {}
        self._cards: "weakref.WeakSet[FlatBandCard]" = weakref.WeakSet()
        self._writing_page = False
        self._closed = False
        self._refresh_timer: Optional[QTimer] = None
        self._pending_refresh_page: Optional[str] = None
        self._axis_refreshing = False
        self.sync_from_active_page(refresh=False)
        self.refresh_axis_from_services()

    # ------------------------------------------------------------------ 状态归属
    @property
    def cards(self):
        return tuple(self._cards)

    @property
    def state(self) -> EffectState:
        """当前活动页面的平带状态；没有页面上下文时使用回退槽。"""
        key = self._active_page_id()
        state = self._states.get(key)
        if state is None:
            state = self._state_for_page_id(key)
        return state

    @state.setter
    def state(self, value: EffectState) -> None:
        self._states[self._active_page_id()] = value

    def register_card(self, card: "FlatBandCard") -> None:
        if self._closed:
            return
        self._cards.add(card)

    def unregister_card(self, card: "FlatBandCard") -> None:
        self._cards.discard(card)

    def _active_page(self):
        workspace = self.workspace
        if workspace is None:
            return None
        try:
            return workspace.active_page()
        except Exception:
            return None

    def _active_page_id(self) -> Optional[str]:
        page = self._active_page()
        text = str(getattr(page, "page_id", "") or "")
        return text or None

    def _page_from_workspace(self, page_id: str):
        workspace = self.workspace
        getter = getattr(workspace, "get_page", None) if workspace is not None else None
        if not callable(getter):
            return None
        try:
            return getter(str(page_id))
        except Exception:
            return None

    def _state_for_page_id(self, page_id: Optional[str]) -> EffectState:
        key = str(page_id) if page_id else None
        state = self._states.get(key)
        if state is not None:
            return state
        state = EffectState()
        if key:
            page = self._page_from_workspace(key)
            payload = self._params_of(page).get(PAGE_PARAM_KEY) if page is not None else None
            if isinstance(payload, Mapping):
                try:
                    state = EffectState.from_state(payload)
                except Exception:
                    state = EffectState()
        self._states[key] = state
        return state

    def _active_view_id(self) -> str:
        workspace = self.workspace
        if workspace is None:
            return ""
        try:
            view = workspace.active_view()
        except Exception:
            return ""
        return str(getattr(view, "view_id", "") or "")

    @staticmethod
    def _params_of(page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else None
        return dict(params) if isinstance(params, Mapping) else {}

    def sync_from_active_page(self, *, refresh: bool = True) -> None:
        page = self._active_page()
        key = str(getattr(page, "page_id", "") or "") or None
        params = self._params_of(page)
        payload = params.get(PAGE_PARAM_KEY)
        parsed: Optional[EffectState] = None
        if isinstance(payload, Mapping):
            try:
                parsed = EffectState.from_state(payload)
            except Exception:
                parsed = None
        # 活动页没有保存参数时必须回到该页默认（无增强），不能沿用上一页状态。
        if parsed is None:
            parsed = EffectState()
        self._states[key] = parsed
        if refresh:
            self.refresh_cards()
        self.ctx_publish_state()

    def ctx_publish_state(self) -> None:
        try:
            self.ctx.publish(
                f"{self.plugin_id}.state_changed",
                {"state": self.state.to_state()},
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ 能量轴
    @staticmethod
    def _axis_signature(axis: Optional[EnergyAxisView]):
        if axis is None:
            return None
        values = np.asarray(axis.values, dtype=np.float64).reshape(-1)
        if values.size:
            span = (float(np.min(values)), float(np.max(values)))
        else:
            span = (0.0, 0.0)
        return (
            values.shape,
            str(axis.unit),
            str(axis.label),
            str(axis.source),
            span,
        )

    @staticmethod
    def _axis_matches(recorded: Optional[np.ndarray], values: np.ndarray) -> bool:
        if recorded is None:
            return False
        try:
            return recorded.shape == values.shape and bool(
                np.allclose(recorded, values, rtol=0.0, atol=1e-12)
            )
        except Exception:
            return False

    def refresh_axis_from_services(self) -> None:
        snapshot = None
        canvas = self.canvas
        if canvas is not None:
            view_id = self._active_view_id()
            if view_id:
                try:
                    snapshot = canvas.capture_view_snapshot(view_id)
                except Exception:
                    snapshot = None
        if snapshot is None and self.data is not None:
            page = self._active_page()
            page_id = str(getattr(page, "page_id", "") or "")
            if page_id:
                try:
                    snapshot = self.data.capture_view_data(page_id=page_id, scope="displayed_current")
                except Exception:
                    snapshot = None
        if snapshot is None:
            return
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if not axes:
            return
        energy = None
        for axis in axes:
            role = str(getattr(axis, "role", "") or "").upper()
            if role == "E":
                energy = axis
                break
        if energy is None and len(axes) >= 3:
            energy = axes[2]
        if energy is None:
            return
        try:
            values = np.ascontiguousarray(
                np.asarray(getattr(energy, "values", ()), dtype=np.float64).reshape(-1)
            )
        except Exception:
            return
        if values.size == 0:
            return
        unit = str(getattr(energy, "unit", "") or "")
        label = str(getattr(energy, "label", "") or "E")
        previous = self._axis_signature(self.axis)
        updated = EnergyAxisView.from_values(values, unit=unit, label=label)
        self.axis = updated
        self._energy_values = values
        page_id = self._active_page_id()
        if page_id:
            self._page_axes[page_id] = values.copy()
        if self._axis_signature(updated) != previous:
            self.refresh_cards()

    def _update_axis_from_hook(self, energy_values, display_range) -> None:
        """显示钩子的能量轴刷新：不伪造缺单位的轴，长度/数值变化时刷新面板（G6-061）。"""
        if self._axis_refreshing:
            return
        try:
            values = np.ascontiguousarray(np.asarray(energy_values, dtype=np.float64).reshape(-1))
        except Exception:
            return
        if values.size == 0:
            return
        active_id = self._active_page_id()
        if active_id is not None:
            if self._axis_matches(self._page_axes.get(active_id), values):
                return
            for pid, recorded in list(self._page_axes.items()):
                if pid != active_id and self._axis_matches(recorded, values):
                    # 其他页面的 3D 视图渲染：不动当前活动页面板。
                    return
        axis = self.axis
        if axis is None:
            self.refresh_axis_from_services()
            axis = self.axis
            if axis is None:
                # 服务快照尚未就绪时不构造 unit="" / source="index" 的假轴。
                return
        if self._axis_matches(axis.values, values):
            return
        self.refresh_axis_from_services()
        axis = self.axis
        if axis is None:
            return
        if self._axis_matches(axis.values, values):
            return
        self._axis_refreshing = True
        try:
            self.axis = EnergyAxisView.from_values(
                values,
                unit=axis.unit,
                label=axis.label,
                source=axis.source,
                value_range=(float(display_range[0]), float(display_range[1])),
            )
            self._energy_values = values
            if active_id is not None:
                self._page_axes[active_id] = values.copy()
        finally:
            self._axis_refreshing = False
        self.refresh_cards()

    def _resolve_state_for_axis(self, energy: np.ndarray, page_id: Optional[str] = None) -> Optional[EffectState]:
        if page_id:
            key = str(page_id)
            if key not in self._page_axes:
                self._page_axes[key] = energy.copy()
            return self._state_for_page_id(key)
        active = self._active_page_id()
        if active is not None:
            if self._axis_matches(self._page_axes.get(active), energy):
                return self._state_for_page_id(active)
            for pid, recorded in list(self._page_axes.items()):
                if pid is not None and self._axis_matches(recorded, energy):
                    return self._state_for_page_id(pid)
            if active not in self._page_axes:
                # 活动页能量轴尚未从服务取得：按活动页归属记录，避免把该轴当成其他页。
                self._page_axes[active] = energy.copy()
                return self._state_for_page_id(active)
            # 活动页已知轴但本次钩子轴不同：可能是该页能量轴长度/单位/范围变化，
            # 先用服务快照刷新真实轴（G6-061）；仍不匹配则不把活动页状态套到未知轴。
            self._update_axis_from_hook(energy, np.asarray([float(np.min(energy)), float(np.max(energy))], dtype=np.float64))
            if self._axis_matches(self._page_axes.get(active), energy):
                return self._state_for_page_id(active)
            return None
        # 无工作区上下文（离屏钩子单测 / 提供者未注入）：使用回退状态。
        state = self._states.get(None)
        if state is None:
            state = EffectState()
            self._states[None] = state
        return state

    @staticmethod
    def _axis_from_metadata(
        energy: np.ndarray,
        display_range,
        axis: Optional[Mapping[str, Any]],
    ) -> Optional[EnergyAxisView]:
        if not isinstance(axis, Mapping):
            return None
        unit = str(axis.get("unit") or "")
        label = str(axis.get("label") or "E")
        source = str(axis.get("source") or "") or ("file" if unit.strip() else "index")
        raw_roi = axis.get("roi")
        if not isinstance(raw_roi, (list, tuple)) or len(raw_roi) != 2:
            raw_roi = axis.get("roi_range") or axis.get("value_range")
        roi_range = None
        try:
            if isinstance(raw_roi, (list, tuple)) and len(raw_roi) == 2:
                roi_range = (float(raw_roi[0]), float(raw_roi[1]))
        except (TypeError, ValueError):
            roi_range = None
        try:
            return EnergyAxisView.from_values(
                energy,
                unit=unit,
                label=label,
                source=source,
                roi_range=roi_range,
                value_range=(float(display_range[0]), float(display_range[1])),
            )
        except Exception:
            return None

    def _apply_axis_metadata(
        self, view: EnergyAxisView, page_id: Optional[str]
    ) -> None:
        values = np.ascontiguousarray(np.asarray(view.values, dtype=np.float64).reshape(-1))
        active = self._active_page_id()
        active_key = str(active) if active else None
        key = str(page_id) if page_id else active_key
        if key is not None:
            self._page_axes[key] = values.copy()
        if active_key is not None and page_id is not None and str(page_id) != active_key:
            return
        previous = self._axis_signature(self.axis)
        self.axis = view
        self._energy_values = values.copy()
        if self._axis_signature(view) != previous:
            self.refresh_cards()

    def multiplier_for(
        self,
        energy_values,
        display_range,
        page_id=None,
        view_id=None,
        *,
        axis: Optional[Mapping[str, Any]] = None,
    ):
        try:
            energy = np.asarray(energy_values, dtype=np.float64).reshape(-1)
        except Exception:
            return np.ones((0,), dtype=np.float64)
        if energy.size == 0:
            return np.ones((0,), dtype=np.float64)
        page_key = str(page_id) if page_id else None
        axis_view = self._axis_from_metadata(energy, display_range, axis)
        if page_key is not None and axis_view is not None:
            self._page_axes[page_key] = energy.copy()
        state = self._resolve_state_for_axis(energy, page_id=page_key)
        if state is None:
            return np.ones(energy.shape, dtype=np.float64)
        active = self._active_page_id()
        if axis_view is not None:
            self._apply_axis_metadata(axis_view, page_key)
        elif page_key is None or page_key == str(active or ""):
            self._update_axis_from_hook(energy, display_range)
        if not state.enabled:
            return np.ones(energy.shape, dtype=np.float64)
        try:
            result = multiplier_for(state.bands, energy_values, state.background)
        except Exception:
            result = None
        if result is None:
            return np.ones(energy.shape, dtype=np.float64)
        try:
            return np.asarray(result, dtype=np.float64).reshape(energy.shape)
        except Exception:
            return np.ones(energy.shape, dtype=np.float64)

    # ------------------------------------------------------------------ 状态变更
    def _schedule_refresh(self, page_id: Optional[str]) -> None:
        canvas = self.canvas
        if canvas is None or self._closed:
            return
        self._pending_refresh_page = page_id
        requester = getattr(canvas, "request_refresh", None)
        if not callable(requester):
            # 兼容仅有 refresh_view 的测试替身 / 旧宿主：保持旧的同步刷新路径。
            self._refresh_views_now()
            return
        try:
            timer = self._refresh_timer
            if timer is None:
                timer = QTimer()
                timer.setSingleShot(True)
                timer.timeout.connect(self._flush_refresh)
                self._refresh_timer = timer
            timer.start(REFRESH_COALESCE_MS)
        except Exception:
            self._refresh_views_now()

    def _flush_refresh(self) -> None:
        self._pending_refresh_page = None
        self._refresh_views_now()

    def _target_refresh_views(self, page_id: str) -> tuple:
        canvas = self.canvas
        if canvas is None:
            return ()
        try:
            attached = [str(v) for v in (canvas.attached_views() or ())]
        except Exception:
            attached = []
        attached_set = set(attached)
        bound = None
        workspace = self.workspace
        lister = getattr(workspace, "list_views", None) if workspace is not None else None
        if callable(lister):
            try:
                records = list(lister() or ())
                bound = [
                    str(getattr(record, "view_id", "") or "")
                    for record in records
                    if str(getattr(record, "page_id", "") or "") == str(page_id)
                ]
            except Exception:
                bound = None
        if bound is None:
            active_view_id = self._active_view_id()
            if active_view_id and (not attached_set or active_view_id in attached_set):
                bound = [active_view_id]
            else:
                bound = list(attached)
        result = []
        for view_id in bound:
            if not view_id:
                continue
            if attached_set and view_id not in attached_set:
                continue
            result.append(view_id)
        return tuple(dict.fromkeys(result))

    def _is_3d_view(self, view_id: str) -> bool:
        """粗判视图是否为 3D 体积视图：2D/1D 快照坐标轴更少，跳过其重算（G6-060）。"""
        canvas = self.canvas
        capture = getattr(canvas, "capture_view_snapshot", None)
        if not callable(capture):
            return True
        try:
            snapshot = capture(view_id)
        except Exception:
            return True
        if snapshot is None:
            return True
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if not axes:
            return True
        return len(axes) >= 3

    def _refresh_views_now(self) -> None:
        if self._closed or self.canvas is None:
            return
        page_id = self._pending_refresh_page or self._active_page_id()
        if not page_id:
            return
        views = self._target_refresh_views(page_id)
        canvas = self.canvas
        requester = getattr(canvas, "request_refresh", None)
        for view_id in views:
            if not self._is_3d_view(view_id):
                continue
            if callable(requester):
                try:
                    requester(
                        view_id,
                        cause="flat_band_opacity",
                        quality="preview",
                        page_id=page_id,
                        display_only=True,
                    )
                    continue
                except TypeError:
                    try:
                        requester(view_id, cause="flat_band_opacity", quality="preview")
                        continue
                    except Exception:
                        pass
                except Exception:
                    continue
            try:
                canvas.refresh_view(view_id)
            except Exception:
                pass

    def on_panel_changed(self) -> None:
        if self._closed:
            return
        self._persist_state(write_page=True, refresh=True)

    def _persist_state(
        self, *, write_page: bool, refresh: bool, page_id: Optional[str] = None
    ) -> None:
        target_id = str(page_id) if page_id else self._active_page_id()
        if target_id:
            state = self._state_for_page_id(target_id)
        else:
            state = self.state
        if write_page and target_id and self.workspace is not None and not self._writing_page:
            self._writing_page = True
            try:
                self.workspace.update_page_params(
                    target_id,
                    {PAGE_PARAM_KEY: state.to_state()},
                    recompute=False,
                )
            except Exception:
                pass
            finally:
                self._writing_page = False
            if target_id == self._active_page_id() and self._energy_values is not None:
                self._page_axes[target_id] = np.asarray(
                    self._energy_values, dtype=np.float64
                ).copy()
        if refresh:
            self._schedule_refresh(target_id)
        self.ctx_publish_state()

    def apply_state_payload(self, payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": "stale_instance", "message": "插件实例已停用。"}
        target_page_id: Optional[str] = None
        if isinstance(payload, Mapping) and payload.get("page_id"):
            target_page_id = str(payload.get("page_id"))
            if self._page_from_workspace(target_page_id) is None:
                return {
                    "ok": False,
                    "code": "page_not_found",
                    "message": f"页面不存在：{target_page_id}",
                }
        try:
            if payload is None:
                state = EffectState()
            elif isinstance(payload, Mapping):
                state = EffectState.from_state(
                    payload.get("state")
                    if "state" in payload and isinstance(payload.get("state"), Mapping)
                    else payload
                )
            else:
                return {"ok": False, "code": "invalid_params", "message": "参数必须是对象。"}
        except Exception as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        key = target_page_id if target_page_id else self._active_page_id()
        self._states[key] = state
        self._persist_state(write_page=True, refresh=True, page_id=target_page_id)
        self.refresh_cards()
        return {"ok": True, "code": "ok", "state": state.to_state()}

    def clear_state(self) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": "stale_instance", "message": "插件实例已停用。"}
        key = self._active_page_id()
        current = self._state_for_page_id(key)
        self._states[key] = EffectState(enabled=current.enabled)
        self._persist_state(write_page=True, refresh=True)
        self.refresh_cards()
        return {"ok": True, "code": "ok", "state": self._states[key].to_state()}

    def reset_for_new_data(self) -> None:
        if self._closed:
            return
        key = self._active_page_id()
        current = self._state_for_page_id(key)
        self._states[key] = EffectState(enabled=current.enabled)
        self._persist_state(write_page=True, refresh=True)
        self.refresh_cards()

    def refresh_cards(self) -> None:
        for card in list(self._cards):
            try:
                card.sync_from_runtime()
            except RuntimeError:
                self._cards.discard(card)
            except Exception:
                pass

    # ------------------------------------------------------------------ 页面/事件
    def on_workspace_event(self, payload: Any = None) -> None:
        if self._closed:
            return
        body = payload if isinstance(payload, Mapping) else {}
        reason = str(body.get("reason") or "")
        if reason == "params" and self._writing_page:
            return
        page = self._active_page()
        page_id = str(getattr(page, "page_id", "") or "")
        body_page_id = str(body.get("page_id") or "")
        if body_page_id and page_id and body_page_id != page_id:
            # 非活动页的参数变化不影响当前卡片。
            return
        if reason == "params" and page is not None:
            key = page_id or None
            params = self._params_of(page)
            payload_state = params.get(PAGE_PARAM_KEY)
            if isinstance(payload_state, Mapping):
                try:
                    loaded = EffectState.from_state(payload_state)
                    current = self._states.get(key)
                    if current is None or loaded.to_state() != current.to_state():
                        self._states[key] = loaded
                        self.refresh_cards()
                except Exception:
                    pass
            else:
                self._states[key] = EffectState()
                self.refresh_cards()
            return
        self.sync_from_active_page(refresh=True)
        self.refresh_axis_from_services()

    def on_source_changed(self, _payload: Any = None) -> None:
        if self._closed:
            return
        self._states.clear()
        self._page_axes.clear()
        self.sync_from_active_page(refresh=True)
        self.refresh_axis_from_services()

    # ------------------------------------------------------------------ 预设
    def export_preset(self, path: Optional[str] = None) -> Optional[str]:
        target = str(path or "").strip()
        if not target:
            target, _filter = QFileDialog.getSaveFileName(
                None, self.text.tr("导出平带增强预设"), "flat_band_preset.json", self.text.tr(PRESET_FILTER)
            )
        if not target:
            return None
        payload = self.state.to_preset(self.axis)
        try:
            with open(target, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
        except OSError as exc:
            self._notify("预设导出失败：{error}", LEVEL_WARNING, error=str(exc))
            return None
        self._notify("已导出 {count} 条平带的预设。", count=len(self.state.bands))
        return target

    def import_preset(self, path: Optional[str] = None) -> bool:
        source = str(path or "").strip()
        if not source:
            source, _filter = QFileDialog.getOpenFileName(
                None, self.text.tr("导入平带增强预设"), "", self.text.tr(PRESET_FILTER)
            )
        if not source:
            return False
        try:
            with open(source, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            self._notify("预设读取失败：{error}", LEVEL_WARNING, error=str(exc))
            return False
        if not isinstance(payload, Mapping):
            self._notify("预设文件格式不正确。", LEVEL_WARNING)
            return False
        restored = self._state_from_saved_payload(payload)
        if restored is None:
            return False
        try:
            warned = preset_unit_mismatch(payload, self.axis, translate=self.text.tr)
            self.state = restored
            self._persist_state(write_page=True, refresh=True)
            self.refresh_cards()
        except Exception as exc:
            self._notify("预设导入失败：{error}", LEVEL_WARNING, error=str(exc))
            return False
        summary = self.text.tr("已导入 {count} 条平带。", count=len(self.state.bands))
        self._notify(f"{summary} {warned}" if warned else summary, LEVEL_WARNING if warned else LEVEL_INFO)
        return True

    def _state_from_saved_payload(self, raw: Any) -> Optional[EffectState]:
        """解析页面/预设保存的状态：更高 schema 警告，解析失败保留当前设置（G6-062）。"""
        schema_raw = raw.get("schema", SCHEMA_VERSION) if isinstance(raw, Mapping) else SCHEMA_VERSION
        try:
            schema = int(schema_raw)
        except (TypeError, ValueError):
            schema = SCHEMA_VERSION
        if schema > SCHEMA_VERSION:
            self._notify(
                "页面保存的参数来自更新的插件版本，已按当前版本尽力恢复。",
                LEVEL_WARNING,
            )
        try:
            if not isinstance(raw, Mapping):
                raise ValueError("状态参数必须是对象。")
            return EffectState.from_state(raw)
        except Exception as exc:
            self._notify("参数恢复失败，已保留当前设置：{error}", LEVEL_WARNING, error=self.text.tr(str(exc)))
            return None

    def _notify(self, message: str, level: str = LEVEL_INFO, **values: Any) -> None:
        shell = self.shell
        if shell is None:
            return
        try:
            shell.show_toast(level, self.text.tr(message, **values))
        except Exception:
            pass

    # ------------------------------------------------------------------ 生命周期
    def state_snapshot(self) -> Dict[str, Any]:
        page = self._active_page()
        return {
            "schema_version": 1,
            "state": self.state.to_state(),
            "page_id": str(getattr(page, "page_id", "") or ""),
        }

    def restore_state_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        if not isinstance(snapshot, Mapping):
            return
        if "state" in snapshot:
            raw = snapshot.get("state")
        else:
            raw = snapshot
        restored = self._state_from_saved_payload(raw)
        if restored is None:
            return
        target = str(snapshot.get("page_id") or "") or self._active_page_id()
        self._states[target] = restored
        self.refresh_cards()
        self.refresh_axis_from_services()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.text.close()
        timer = self._refresh_timer
        self._refresh_timer = None
        if timer is not None:
            try:
                timer.stop()
                timer.deleteLater()
            except Exception:
                pass
        self._pending_refresh_page = None
        self._cards.clear()
        self._states.clear()
        self._page_axes.clear()
        self.axis = None
        self._energy_values = None


class FlatBandCard(QFrame):
    """右侧卡片：平带增强面板；使用插件自己的 PluginContext 查找运行时。"""

    def __init__(self, parent: Optional[QWidget] = None, runtime: Optional[FlatBandRuntime] = None) -> None:
        super().__init__(parent)
        self.setObjectName("flat_band_card")
        self.setProperty("i18nScope", PLUGIN_ID)
        self._runtime = runtime
        self._disposed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        title = QLabel("平带增强", self)
        title.setObjectName("flat_band_card_title")
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        from .controls import FlatBandPanel

        state = runtime.state if runtime is not None else EffectState()
        self.panel = FlatBandPanel(state, self, text=getattr(runtime, "text", None))
        self.panel.setObjectName("flat_band_panel")
        layout.addWidget(self.panel)
        self.panel.changed.connect(self._on_changed)
        self.panel.preset_export_requested.connect(self._on_export_preset)
        self.panel.preset_import_requested.connect(self._on_import_preset)
        self.destroyed.connect(self._on_destroyed)
        if runtime is not None:
            runtime.register_card(self)
            if runtime.axis is not None:
                self.panel.sync_context(runtime.axis)

    def sync_from_runtime(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        self.panel.state = runtime.state
        self.panel.refresh_from_state(runtime.axis)
        if runtime.axis is not None:
            self.panel.sync_context(runtime.axis)

    def _on_changed(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        runtime.on_panel_changed()

    def _on_export_preset(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        runtime.export_preset()

    def _on_import_preset(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        runtime.import_preset()

    def _on_destroyed(self, *_args) -> None:
        self._disposed = True
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            runtime.unregister_card(self)

    def dispose(self) -> None:
        self._on_destroyed()


def make_agent_tools() -> tuple:
    schema_empty = {"type": "object", "properties": {}, "required": []}
    return (
        AgentToolContribution(
            tool_id="flat_band_opacity:set_state",
            title="设置平带增强参数",
            description_plain="设置平带增强的总开关、背景保留与平带列表；页面状态写入当前页参数并刷新显示。",
            command_id=COMMAND_SET_STATE,
            parameters_schema={
                "type": "object",
                "properties": {
                    "state": {"type": "object", "description": "EffectState 字典（enabled/background/bands）"}
                },
                "required": [],
                "additionalProperties": True,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("设置平带增强背景 0.2 与一条 0 eV 平带",),
        ),
        AgentToolContribution(
            tool_id="flat_band_opacity:clear",
            title="清空平带列表",
            description_plain="清空当前页面的全部平带条目，保留总开关状态。",
            command_id=COMMAND_CLEAR,
            parameters_schema=schema_empty,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("清空当前页面的平带条目",),
        ),
    )


class FlatBandOpacityPlugin(BandScopePlugin):
    """平带增强 2.0 插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[FlatBandRuntime] = None
        self._commands: Dict[str, Any] = {}

    @property
    def runtime(self) -> Optional[FlatBandRuntime]:
        return self._runtime

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        runtime = FlatBandRuntime(
            ctx,
            shell=ctx.get_service(CORE_SHELL, required=False),
            workspace=ctx.get_service(CORE_WORKSPACE, required=False),
            canvas=ctx.get_service(CORE_CANVAS, required=False),
            data=ctx.get_service(CORE_DATA, required=False),
        )
        self._runtime = runtime
        _RUNTIMES[ctx.instance_token] = runtime
        hook = EnergyOpacityHook(runtime, ctx.plugin_id)
        ctx.contribute(EXT_VOLUME_DISPLAY_HOOKS, hook)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_ID,
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=20.0,
                when=VisibilityPredicate(view_kinds=("3d",)),
                widget_factory=create_flat_band_card,
            ),
        )
        for tool in make_agent_tools():
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, runtime.on_workspace_event)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_CREATED, runtime.on_workspace_event)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, runtime.on_workspace_event)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, runtime.on_workspace_event)
        ctx.subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, runtime.on_source_changed)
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

        def _set_state(**kwargs):
            return runtime.apply_state_payload(kwargs)

        def _clear(**_kwargs):
            return runtime.clear_state()

        for command_id, title, handler in (
            (COMMAND_SET_STATE, "设置平带增强参数", _set_state),
            (COMMAND_CLEAR, "清空平带增强条目", _clear),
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
            return {"schema_version": 1, "state": EffectState().to_state()}
        return runtime.state_snapshot()

    def restore_state(self, state: Mapping[str, Any]) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.restore_state_snapshot(state)


__all__ = [
    "COMMAND_CLEAR",
    "COMMAND_SET_STATE",
    "FlatBandCard",
    "FlatBandOpacityPlugin",
    "FlatBandRuntime",
    "EnergyOpacityHook",
    "HOOK_ID",
    "PAGE_PARAM_KEY",
    "PLUGIN_ID",
    "PLUGIN_VERSION",
    "SLOT_ID",
    "create_flat_band_card",
    "make_agent_tools",
]
