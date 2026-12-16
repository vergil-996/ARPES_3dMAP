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
from PyQt5.QtCore import Qt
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
from bandscope.ui import theme

from .effect import EnergyAxisView, EffectState, SCHEMA_VERSION, multiplier_for, preset_unit_mismatch

PLUGIN_ID = "flat_band_opacity"
PLUGIN_VERSION = "2.0.0"
HOOK_ID = "flat_band_opacity.energy_opacity"
SLOT_ID = "flat_band_opacity:card"
PAGE_PARAM_KEY = "flat_band_opacity"
COMMAND_SET_STATE = "flat_band_opacity:set_state"
COMMAND_CLEAR = "flat_band_opacity:clear"
PRESET_FILTER = "平带增强预设 (*.json)"
LEVEL_INFO = "info"
LEVEL_WARNING = "warning"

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

    def energy_opacity_multiplier(self, energy_values, display_range):
        runtime = self._runtime
        if runtime is None:
            return None
        return runtime.multiplier_for(energy_values, display_range)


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
        self.plugin_id = str(getattr(ctx, "plugin_id", PLUGIN_ID))
        self.shell = shell
        self.workspace = workspace
        self.canvas = canvas
        self.data = data
        self.state = EffectState()
        self.axis: Optional[EnergyAxisView] = None
        self._energy_values: Optional[np.ndarray] = None
        self._cards: "weakref.WeakSet[FlatBandCard]" = weakref.WeakSet()
        self._writing_page = False
        self._closed = False
        self._load_settings_defaults()
        self.sync_from_active_page(refresh=False)
        self.refresh_axis_from_services()

    # ------------------------------------------------------------------ 状态归属
    @property
    def cards(self):
        return tuple(self._cards)

    def register_card(self, card: "FlatBandCard") -> None:
        if self._closed:
            return
        self._cards.add(card)

    def unregister_card(self, card: "FlatBandCard") -> None:
        self._cards.discard(card)

    def _load_settings_defaults(self) -> None:
        try:
            stored = self.ctx.settings_store().get("state")
        except Exception:
            stored = None
        if isinstance(stored, Mapping):
            try:
                self.state = EffectState.from_state(stored)
            except Exception:
                pass

    def _store_settings_state(self) -> None:
        try:
            self.ctx.settings_store().set("state", self.state.to_state())
        except Exception:
            pass

    def _active_page(self):
        workspace = self.workspace
        if workspace is None:
            return None
        try:
            return workspace.active_page()
        except Exception:
            return None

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
        params = self._params_of(page)
        payload = params.get(PAGE_PARAM_KEY)
        if isinstance(payload, Mapping):
            try:
                self.state = EffectState.from_state(payload)
            except Exception:
                pass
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
            values = np.asarray(getattr(energy, "values", ()), dtype=np.float64).reshape(-1)
        except Exception:
            return
        unit = str(getattr(energy, "unit", "") or "")
        label = str(getattr(energy, "label", "") or "E")
        self._energy_values = values
        self.axis = EnergyAxisView.from_values(values, unit=unit, label=label)

    def _update_axis_from_hook(self, energy_values, display_range) -> None:
        try:
            values = np.asarray(energy_values, dtype=np.float64).reshape(-1)
        except Exception:
            return
        if values.size == 0:
            return
        self._energy_values = values
        if self.axis is not None and self.axis.values.shape == values.shape:
            try:
                if np.allclose(self.axis.values, values, rtol=0.0, atol=1e-12):
                    return
            except Exception:
                pass
        if self.axis is None:
            self.axis = EnergyAxisView.from_values(
                values,
                unit="",
                label="E",
                source="index",
                value_range=(display_range[0], display_range[1]),
            )

    def multiplier_for(self, energy_values, display_range):
        self._update_axis_from_hook(energy_values, display_range)
        try:
            energy = np.asarray(energy_values, dtype=np.float64).reshape(-1)
        except Exception:
            return np.ones((0,), dtype=np.float64)
        if not self.state.enabled:
            return np.ones(energy.shape, dtype=np.float64)
        try:
            result = multiplier_for(self.state.bands, energy_values, self.state.background)
        except Exception:
            result = None
        if result is None:
            return np.ones(energy.shape, dtype=np.float64)
        return result

    # ------------------------------------------------------------------ 状态变更
    def on_panel_changed(self) -> None:
        if self._closed:
            return
        self._persist_state(write_page=True, refresh=True)

    def _persist_state(self, *, write_page: bool, refresh: bool) -> None:
        self._store_settings_state()
        page = self._active_page()
        page_id = str(getattr(page, "page_id", "") or "")
        if write_page and page_id and self.workspace is not None and not self._writing_page:
            self._writing_page = True
            try:
                self.workspace.update_page_params(
                    page_id,
                    {PAGE_PARAM_KEY: self.state.to_state()},
                    recompute=False,
                )
            except Exception:
                pass
            finally:
                self._writing_page = False
        if refresh and self.canvas is not None:
            try:
                views = tuple(self.canvas.attached_views() or ())
            except Exception:
                views = ()
            for view_id in views:
                try:
                    self.canvas.refresh_view(str(view_id))
                except Exception:
                    pass
        self.ctx_publish_state()

    def apply_state_payload(self, payload: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": "stale_instance", "message": "插件实例已停用。"}
        try:
            if payload is None:
                state = EffectState()
            elif isinstance(payload, Mapping):
                state = EffectState.from_state(payload.get("state") if "state" in payload and isinstance(payload.get("state"), Mapping) else payload)
            else:
                return {"ok": False, "code": "invalid_params", "message": "参数必须是对象。"}
        except Exception as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        self.state = state
        self._persist_state(write_page=True, refresh=True)
        self.refresh_cards()
        return {"ok": True, "code": "ok", "state": self.state.to_state()}

    def clear_state(self) -> Dict[str, Any]:
        if self._closed:
            return {"ok": False, "code": "stale_instance", "message": "插件实例已停用。"}
        self.state = EffectState(enabled=self.state.enabled)
        self._persist_state(write_page=True, refresh=True)
        self.refresh_cards()
        return {"ok": True, "code": "ok", "state": self.state.to_state()}

    def reset_for_new_data(self) -> None:
        if self._closed:
            return
        self.state = EffectState(enabled=self.state.enabled)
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
            params = self._params_of(page)
            payload_state = params.get(PAGE_PARAM_KEY)
            if isinstance(payload_state, Mapping):
                try:
                    loaded = EffectState.from_state(payload_state)
                    if loaded.to_state() != self.state.to_state():
                        self.state = loaded
                        self.refresh_cards()
                except Exception:
                    pass
            return
        self.sync_from_active_page(refresh=True)
        self.refresh_axis_from_services()

    def on_source_changed(self, _payload: Any = None) -> None:
        self.reset_for_new_data()
        self.refresh_axis_from_services()

    # ------------------------------------------------------------------ 预设
    def export_preset(self, path: Optional[str] = None) -> Optional[str]:
        target = str(path or "").strip()
        if not target:
            target, _filter = QFileDialog.getSaveFileName(
                None, "导出平带增强预设", "flat_band_preset.json", PRESET_FILTER
            )
        if not target:
            return None
        payload = self.state.to_preset(self.axis)
        try:
            with open(target, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
        except OSError as exc:
            self._notify(f"预设导出失败：{exc}", LEVEL_WARNING)
            return None
        self._notify(f"已导出 {len(self.state.bands)} 条平带的预设。")
        return target

    def import_preset(self, path: Optional[str] = None) -> bool:
        source = str(path or "").strip()
        if not source:
            source, _filter = QFileDialog.getOpenFileName(
                None, "导入平带增强预设", "", PRESET_FILTER
            )
        if not source:
            return False
        try:
            with open(source, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            self._notify(f"预设读取失败：{exc}", LEVEL_WARNING)
            return False
        if not isinstance(payload, Mapping):
            self._notify("预设文件格式不正确。", LEVEL_WARNING)
            return False
        try:
            warned = preset_unit_mismatch(payload, self.axis)
            self.state = EffectState.from_state(payload)
            self._persist_state(write_page=True, refresh=True)
            self.refresh_cards()
        except Exception as exc:
            self._notify(f"预设导入失败：{exc}", LEVEL_WARNING)
            return False
        summary = f"已导入 {len(self.state.bands)} 条平带。"
        self._notify(f"{summary} {warned}" if warned else summary, LEVEL_WARNING if warned else LEVEL_INFO)
        return True

    def _notify(self, message: str, level: str = LEVEL_INFO) -> None:
        shell = self.shell
        if shell is None:
            return
        try:
            shell.show_toast(level, message)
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
        raw = snapshot.get("state") if isinstance(snapshot.get("state"), Mapping) else snapshot
        try:
            self.state = EffectState.from_state(raw)
        except Exception:
            return
        self.refresh_cards()
        self.refresh_axis_from_services()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cards.clear()
        self.axis = None
        self._energy_values = None


class FlatBandCard(QFrame):
    """右侧卡片：平带增强面板；使用插件自己的 PluginContext 查找运行时。"""

    def __init__(self, parent: Optional[QWidget] = None, runtime: Optional[FlatBandRuntime] = None) -> None:
        super().__init__(parent)
        self.setObjectName("flat_band_card")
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
        self.panel = FlatBandPanel(state, self)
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
