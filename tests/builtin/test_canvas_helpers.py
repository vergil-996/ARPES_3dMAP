# -*- coding: utf-8 -*-
"""R5-Canvas 测试支撑：合成快照、记录型工具/页控制器/插件与隔离内核辅助。"""
from __future__ import annotations

import os
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.contracts.canvas import EventAction, PointerEvent2D, PointerEvent3D, RaySegment3D
from bandscope.contracts.data import (
    AxisSpec,
    DataKind,
    DataScope,
    DataSnapshot,
    ScanAxisSpec,
)
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import PageRecord

_APP = None


def ensure_app():
    global _APP
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _APP = app
    return app


# --------------------------------------------------------------------------- 合成快照


def make_map_snapshot(
    *,
    e_flipped: bool = False,
    z_rotated: bool = False,
    rotation_deg: float = 0.0,
) -> DataSnapshot:
    """非均匀、双向刻度 2D 快照：形状 (5, 4)。"""
    x_values = np.array([0.0, 0.1, 0.4, 1.0], dtype=np.float64)
    y_values = np.array([-2.0, -1.0, 0.0, 0.5, 2.0], dtype=np.float64)
    array = (np.arange(20, dtype=np.float32).reshape(5, 4) + 1.0) / 20.0
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="synth-source",
        array=array,
        axes=(
            AxisSpec("x", "kx", "1/A", x_values, True, False),
            AxisSpec("y", "E", "eV", y_values, True, False),
        ),
        data_generation=1,
        e_flipped=bool(e_flipped),
        z_rotated=bool(z_rotated),
        rotation_deg=float(rotation_deg),
    )


def make_curve_snapshot() -> DataSnapshot:
    x_values = np.linspace(0.0, 1.0, 8, dtype=np.float64)
    y_values = x_values * x_values + 0.5
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.CURVE_1D,
        source_id="synth-source",
        array=y_values.astype(np.float32),
        axes=(AxisSpec("x", "E", "eV", x_values, True, True),),
        data_generation=1,
    )


def linear_volume_values(shape: Tuple[int, int, int] = (9, 7, 5)) -> np.ndarray:
    """三线性插值可精确恢复的多线性场：1 + 0.5i + 0.25j + 0.125k。"""
    nx, ny, nz = shape
    return np.fromfunction(
        lambda i, j, k: 1.0 + 0.5 * i + 0.25 * j + 0.125 * k,
        (nx, ny, nz),
        dtype=np.float64,
    )


def linear_field_from_voxel(i: float, j: float, k: float) -> float:
    return 1.0 + 0.5 * float(i) + 0.25 * float(j) + 0.125 * float(k)


def make_volume_snapshot(
    *,
    shape: Tuple[int, int, int] = (9, 7, 5),
    nonuniform: bool = True,
) -> DataSnapshot:
    nx, ny, nz = shape
    if nonuniform:
        x_values = np.array([-1.0, -0.7, -0.2, 0.0, 0.15, 0.4, 0.55, 0.8, 1.0][:nx], dtype=float)
        if x_values.size != nx:
            x_values = np.linspace(-1.0, 1.0, nx)
        y_values = np.array([-2.0, -1.4, -0.6, 0.0, 0.7, 1.3, 2.0][:ny], dtype=float)
        if y_values.size != ny:
            y_values = np.linspace(-2.0, 2.0, ny)
        e_values = np.array([0.0, 0.4, 1.2, 2.5, 4.0][:nz], dtype=float)
        if e_values.size != nz:
            e_values = np.linspace(0.0, 4.0, nz)
    else:
        x_values = np.linspace(-1.0, 1.0, nx)
        y_values = np.linspace(-2.0, 2.0, ny)
        e_values = np.linspace(0.0, 4.0, nz)
    array = linear_volume_values(shape).astype(np.float32)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id="synth-3d",
        array=array,
        axes=(
            AxisSpec("x", "kx", "1/A", x_values, True, False),
            AxisSpec("y", "ky", "1/A", y_values, True, False),
            AxisSpec("e", "E", "eV", e_values, True, False),
        ),
        data_generation=1,
    )


def make_volume4d_snapshot(shape: Tuple[int, int, int, int] = (5, 4, 3, 4)) -> DataSnapshot:
    nx, ny, nz, nt = shape
    scan_values = np.array([0.0, 10.0, 25.0, 60.0][:nt], dtype=np.float64)
    if scan_values.size != nt:
        scan_values = np.linspace(0.0, 60.0, nt)
    array = np.empty(shape, dtype=np.float32)
    base = linear_volume_values((nx, ny, nz))
    for frame in range(nt):
        array[:, :, :, frame] = (base * (frame + 1) + 100.0 * frame).astype(np.float32)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_4D,
        source_id="synth-4d",
        array=array,
        axes=(
            AxisSpec("x", "kx", "1/A", np.linspace(-1.0, 1.0, nx), True, True),
            AxisSpec("y", "ky", "1/A", np.linspace(-2.0, 2.0, ny), True, True),
            AxisSpec("e", "E", "eV", np.linspace(0.0, 4.0, nz), True, True),
        ),
        data_generation=1,
        scan=ScanAxisSpec("time", "t", "fs", scan_values, True, nt),
    )


# --------------------------------------------------------------------------- 记录替身


class _HarnessExtensionOwnersPlugin(BandScopePlugin):
    """把 HarnessKernel 的贡献记录暴露为 kernel.extension_owners（仅测试替身用）。"""

    def __init__(self, kernel):
        self._kernel = kernel

    def activate(self, ctx):
        kernel = self._kernel

        class _Owners:
            def health_check(self):
                return True

            def contribution_owner(self, extension_point, item):
                for entry_item, owner in kernel._contributions.get(str(extension_point), []):
                    if entry_item is item:
                        return str(getattr(owner, "plugin_id", "") or "")
                return ""

            def contribution_context(self, extension_point, item):
                for entry_item, owner in kernel._contributions.get(str(extension_point), []):
                    if entry_item is item and getattr(owner, "active", False):
                        return owner.context
                return None

        ctx.register_service("kernel.extension_owners", _Owners(), version="2.0")


def install_harness_extension_owners(kernel):
    if kernel.service("kernel.extension_owners") is not None:
        return None
    return kernel.activate(
        _HarnessExtensionOwnersPlugin(kernel),
        plugin_id="harness.extension_owners",
        version="2.0.0",
    )


class RecordingTool:
    def __init__(
        self,
        tool_id: str = "probe-tool",
        *,
        group: str = "pointer_tool",
        action: EventAction = EventAction.PASS_THROUGH,
        actions: Optional[Mapping[str, Any]] = None,
        raise_on: Optional[Iterable[str]] = None,
        owner_plugin_id: str = "",
    ) -> None:
        self.tool_id = tool_id
        self.exclusivity_group = group
        self.default_action = action
        self.actions: Dict[str, Any] = dict(actions or {})
        self.raise_on = set(raise_on or ())
        self.owner_plugin_id = owner_plugin_id
        self.events: List[Any] = []
        self.activated: List[str] = []
        self.deactivated: List[Tuple[str, str]] = []

    def on_activate(self, view_id: str) -> None:
        self.activated.append(view_id)

    def on_deactivate(self, view_id: str, reason: str = "preempted") -> None:
        self.deactivated.append((view_id, reason))

    def on_pointer_event(self, event: Any) -> EventAction:
        self.events.append(event)
        if getattr(event, "phase", "") in self.raise_on:
            raise RuntimeError("probe tool failure")
        spec = self.actions.get(getattr(event, "phase", ""), self.default_action)
        if callable(spec):
            return spec(event)
        return spec


class ToolProvider:
    def __init__(self, tool: Any, *, tool_id: Optional[str] = None, owner_plugin_id: str = "") -> None:
        self.tool = tool
        self.tool_id = str(tool_id or getattr(tool, "tool_id", "probe-tool"))
        self.title = self.tool_id
        self.anchor_id = None
        if owner_plugin_id:
            self.owner_plugin_id = owner_plugin_id


class FakeViewController:
    """自定义页控制器替身：记录主题/焦点/更新转发与 dispose 次数。"""

    def __init__(
        self,
        view_id: str,
        page: Any,
        parent_widget: Any = None,
        *,
        widget: Optional[QWidget] = None,
        state: Optional[Dict[str, Any]] = None,
        fail_restore: bool = False,
        label: str = "controller",
    ) -> None:
        self.view_id = view_id
        self.page = page
        self.label = label
        self._widget = widget if widget is not None else QWidget(parent_widget if isinstance(parent_widget, QWidget) else None)
        self._widget.setObjectName(f"fake_page_{label}")
        self.state = dict(state or {"value": 0})
        self.fail_restore = bool(fail_restore)
        self.disposed = 0
        self.theme_events: List[str] = []
        self.focus_events: List[bool] = []
        self.page_updates: List[Any] = []
        self.restored_states: List[Any] = []

    def widget(self) -> QWidget:
        return self._widget

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return dict(self.state)

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        self.restored_states.append(state)
        if self.fail_restore:
            raise RuntimeError("probe restore failure")
        self.state = dict(state or {})
    def dispose(self) -> None:
        self.disposed += 1

    def on_theme_changed(self, theme: str) -> None:
        self.theme_events.append(str(theme))

    def on_view_focus_changed(self, focused: bool) -> None:
        self.focus_events.append(bool(focused))

    def on_page_updated(self, page: Any) -> None:
        self.page_updates.append(page)


class MinimalViewController:
    """只实现必选 PageViewController 方法的控制器（测试可选钩子缺失）。"""

    def __init__(self, view_id: str, page: Any, parent_widget: Any = None) -> None:
        self.view_id = view_id
        self.page = page
        self._widget = QWidget(parent_widget if isinstance(parent_widget, QWidget) else None)
        self.disposed = 0
        self.state = {"minimal": True}

    def widget(self) -> QWidget:
        return self._widget

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return dict(self.state)

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        self.state = dict(state or {})

    def dispose(self) -> None:
        self.disposed += 1


class FakePageProvider:
    def __init__(
        self,
        page_kind: str,
        *,
        surface_kind: str = "custom_widget",
        model: Any = None,
        model_factory: Optional[Callable[[Any], Any]] = None,
        controller_factory: Optional[Callable[..., Any]] = None,
        requires_source: bool = False,
        fail_compute: bool = False,
        fail_controller: bool = False,
    ) -> None:
        self.page_kind = page_kind
        self.display_name = page_kind
        self.requires_source = bool(requires_source)
        self.can_duplicate = True
        self.surface_kind = surface_kind
        self.export_formats: Tuple[str, ...] = ()
        self.model = model
        self.model_factory = model_factory
        self.controller_factory = controller_factory
        self.fail_compute = bool(fail_compute)
        self.fail_controller = bool(fail_controller)
        self.compute_calls: List[Tuple[Any, Any]] = []
        self.controller_calls: List[Tuple[str, Any, Any]] = []
        self.controllers: List[Any] = []

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        return dict(init_args)

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        self.compute_calls.append((page, data))
        if self.fail_compute:
            raise RuntimeError("probe compute failure")
        if self.model_factory is not None:
            return self.model_factory(page)
        return self.model

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any) -> Any:
        self.controller_calls.append((view_id, page, parent_widget))
        if self.fail_controller:
            raise RuntimeError("probe controller failure")
        if self.controller_factory is not None:
            controller = self.controller_factory(view_id, page, parent_widget, ctx)
        else:
            controller = FakeViewController(view_id, page, parent_widget)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return {}

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return dict(payload)

    def export_payload(self, page: Any, format_id: str, data: Any) -> Any:
        raise RuntimeError("probe export not implemented")


class ContribPlugin(BandScopePlugin):
    """向 harness 内核贡献页型 / 画布工具 / 显示钩子的测试插件。"""

    def __init__(
        self,
        *,
        page_types: Sequence[Any] = (),
        canvas_tools: Sequence[Any] = (),
        volume_hooks: Sequence[Any] = (),
        on_activate: Optional[Callable[[Any], None]] = None,
        service_id: Optional[str] = None,
        service_impl: Any = None,
    ) -> None:
        self.page_types = tuple(page_types)
        self.canvas_tools = tuple(canvas_tools)
        self.volume_hooks = tuple(volume_hooks)
        self.on_activate_cb = on_activate
        self.service_id = service_id
        self.service_impl = service_impl
        self.ctx: Any = None

    def activate(self, ctx: Any) -> None:
        self.ctx = ctx
        for provider in self.page_types:
            ctx.contribute("ext.page_types", provider)
        for provider in self.canvas_tools:
            ctx.contribute("ext.canvas_tools", provider)
        for hook in self.volume_hooks:
            ctx.contribute("ext.volume_display_hooks", hook)
        if self.service_id and self.service_impl is not None:
            ctx.register_service(self.service_id, self.service_impl, version="2.0")
        if self.on_activate_cb is not None:
            self.on_activate_cb(ctx)


def make_page(
    page_id: str,
    page_kind: str,
    owner_plugin_id: str,
    *,
    title: str = "page",
    source_id: Optional[str] = None,
) -> PageRecord:
    return PageRecord(
        page_id=page_id,
        source_id=source_id,
        parent_page_id=None,
        page_kind=page_kind,
        owner_plugin_id=owner_plugin_id,
        title=title,
    )


def make_press_2d(
    view_id: str,
    viewport_xy: Tuple[float, float],
    *,
    phase: str = "press",
    button: str = "left",
    data_xy: Optional[Tuple[float, float]] = None,
    page_id: str = "",
    modifiers: frozenset = frozenset(),
    tolerance: Tuple[float, float] = (0.0, 0.0),
    wheel_delta: float = 0.0,
) -> PointerEvent2D:
    return PointerEvent2D(
        view_id=view_id,
        page_id=page_id,
        phase=phase,
        button=button,
        modifiers=frozenset(modifiers),
        viewport_xy=(float(viewport_xy[0]), float(viewport_xy[1])),
        data_xy=data_xy,
        in_axes=bool(data_xy is not None),
        pixel_tolerance_data=(float(tolerance[0]), float(tolerance[1])),
        wheel_delta=float(wheel_delta),
    )


def make_press_3d(
    view_id: str,
    viewport_xy: Tuple[float, float],
    *,
    ray: Optional[RaySegment3D] = None,
    phase: str = "press",
    button: str = "left",
    page_id: str = "",
    modifiers: frozenset = frozenset(),
    display_scope: str = "static_3d",
    frame_index: Optional[int] = None,
    time_interval: Optional[Tuple[float, float]] = None,
    wheel_delta: float = 0.0,
) -> PointerEvent3D:
    if ray is None:
        ray = RaySegment3D(origin_world=(0.0, -2.0, 0.0), direction_world=(0.0, 1.0, 0.0))
    return PointerEvent3D(
        view_id=view_id,
        page_id=page_id,
        phase=phase,
        button=button,
        modifiers=frozenset(modifiers),
        viewport_xy=(float(viewport_xy[0]), float(viewport_xy[1])),
        ray=ray,
        display_scope=display_scope,
        frame_index=frame_index,
        time_interval=time_interval,
        wheel_delta=float(wheel_delta),
    )


__all__ = [
    "ContribPlugin",
    "FakePageProvider",
    "FakeViewController",
    "MinimalViewController",
    "RecordingTool",
    "ToolProvider",
    "ensure_app",
    "linear_field_from_voxel",
    "linear_volume_values",
    "make_curve_snapshot",
    "make_map_snapshot",
    "make_page",
    "make_press_2d",
    "make_press_3d",
    "make_volume4d_snapshot",
    "make_volume_snapshot",
]
