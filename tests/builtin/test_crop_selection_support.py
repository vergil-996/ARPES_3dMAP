# -*- coding: utf-8 -*-
"""R6B-CropSelection 测试支撑：合成数据、契约替身与离屏装配。

仅使用合成数组与内存替身，不读取实验文件或用户设置；3D 画布走
`builtin.canvas` 的非原生离屏面，不嵌入 Win32 QVTK。
"""
from __future__ import annotations

import copy
import os
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.contracts.canvas import (
    EventAction,
    PointerEvent2D,
    PointerEvent3D,
    RaySegment3D,
)
from bandscope.contracts.data import (
    AxisSpec,
    DataKind,
    DataScope,
    DataSnapshot,
)
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    PageRecord,
    ViewRecord,
    ViewState,
    WorkspaceReceipt,
)
from bandscope.contracts.ui import CommandReceipt

from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
)
from tests.support.plugin2_harness import HarnessKernel


# --------------------------------------------------------------------------- 合成快照

def map_axes(
    *,
    x_values: Optional[Sequence[float]] = None,
    y_values: Optional[Sequence[float]] = None,
    e_values: Optional[Sequence[float]] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    x = np.asarray(x_values if x_values is not None else np.arange(6, dtype=float), dtype=float)
    y = np.asarray(y_values if y_values is not None else np.array([10.0, 20.0, 30.0, 40.0, 50.0]), dtype=float)
    e = np.asarray(e_values if e_values is not None else np.array([0.0, 1.0, 2.0, 3.0]), dtype=float)
    return x, y, e


def make_map_snapshot(
    *,
    rotation_deg: float = 0.0,
    e_flipped: bool = False,
    normal_axis: str = "E",
    normal_index: int = 1,
    x_values: Optional[Sequence[float]] = None,
    y_values: Optional[Sequence[float]] = None,
    e_values: Optional[Sequence[float]] = None,
    array: Optional[np.ndarray] = None,
) -> DataSnapshot:
    """构造 2D 切片裁剪快照：array 形状为 (len(x), len(y))（与 crop_model 一致）。"""
    x, y, e = map_axes(x_values=x_values, y_values=y_values, e_values=e_values)
    if array is None:
        data = (np.arange(x.size * y.size, dtype=np.float32).reshape(x.size, y.size) + 1.0)
    else:
        data = np.asarray(array, dtype=np.float32)
    roles = [key for key in ("X", "Y", "E") if key != normal_axis]
    axis_values = {"X": x, "Y": y, "E": e}
    axes = tuple(
        AxisSpec(role, role.lower(), "", axis_values[role], True, False)
        for role in roles
    )
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="synth-source",
        array=data,
        axes=axes,
        data_generation=1,
        rotation_deg=float(rotation_deg),
        e_flipped=bool(e_flipped),
        metadata={
            "axes_roles": roles,
            "slice": {"axis": normal_axis, "index": int(normal_index)},
        },
    )


def surface_map_model(page_id: str, snapshot: DataSnapshot) -> DataSnapshot:
    """把裁剪口径的 2D 快照转成内置 2D 渲染面要求的 (ny, nx) 行主序模型。"""
    array = np.asarray(snapshot.array)
    transposed = np.ascontiguousarray(array.T)
    axes = tuple(snapshot.axes[:2])
    # 渲染面按 x 轴列、y 轴行解释二维数组。
    from dataclasses import replace

    return replace(
        snapshot,
        kind=DataKind.MAP_2D,
        array=transposed,
        axes=axes,
        metadata={
            **dict(getattr(snapshot, "metadata", None) or {}),
            # 已是行列顺序：与 display_map 转置后的标记一致，渲染面不再二次转置。
            "image_order": "yx",
            "result_shape": tuple(int(size) for size in transposed.shape),
        },
    )


def make_volume_snapshot(
    *,
    shape: Tuple[int, int, int] = (5, 4, 3),
    rotation_deg: float = 0.0,
    e_flipped: bool = False,
    array: Optional[np.ndarray] = None,
) -> DataSnapshot:
    nx, ny, ne = int(shape[0]), int(shape[1]), int(shape[2])
    x = np.linspace(-2.0, 2.0, nx)
    y = np.linspace(0.0, float(ny - 1), ny)
    e = np.linspace(0.0, float(ne - 1), ne)
    if array is None:
        data = (
            1.0
            + np.arange(nx, dtype=np.float32)[:, None, None]
            + 0.1 * np.arange(ny, dtype=np.float32)[None, :, None]
            + 0.01 * np.arange(ne, dtype=np.float32)[None, None, :]
        )
    else:
        data = np.asarray(array, dtype=np.float32)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id="synth-3d",
        array=data,
        axes=(
            AxisSpec("X", "kx", "1/A", x, True, False),
            AxisSpec("Y", "ky", "1/A", y, True, False),
            AxisSpec("E", "E", "eV", e, True, False),
        ),
        data_generation=1,
        rotation_deg=float(rotation_deg),
        e_flipped=bool(e_flipped),
        metadata={
            "axes_roles": ["X", "Y", "E"],
            "source_shape": (nx, ny, ne),
        },
    )


def axes_for_snapshot(snapshot: DataSnapshot) -> Tuple[AxisSpec, ...]:
    """由快照自身轴构造完整空间轴；二维切片补一条法向 E 轴长度 4。"""
    axes = list(snapshot.axes)
    roles = {str(axis.role).upper() for axis in axes}
    if "E" not in roles:
        axes.append(AxisSpec("E", "E", "eV", np.array([0.0, 1.0, 2.0, 3.0]), True, False))
    return tuple(axes)


def full_axis_specs(shape: Tuple[int, int, int] = (6, 5, 4)) -> Tuple[AxisSpec, ...]:
    nx, ny, ne = int(shape[0]), int(shape[1]), int(shape[2])
    return (
        AxisSpec("X", "kx", "1/A", np.linspace(-1.0, 1.0, nx), True, False),
        AxisSpec("Y", "ky", "1/A", np.linspace(-2.0, 2.0, ny), True, False),
        AxisSpec("E", "E", "eV", np.linspace(0.0, 4.0, ne), True, False),
    )


# --------------------------------------------------------------------------- 契约替身

#: 冻结契约允许的方法白名单（模拟内核默认拒绝代理）。
_CONTRACT_METHODS: Dict[str, frozenset] = {
    CORE_WORKSPACE: frozenset(
        {
            "open_empty_view", "attach_page_to_view", "duplicate_page", "create_page",
            "list_sources", "active_source_id", "switch_source", "list_pages", "get_page",
            "rename_page", "delete_page", "list_views", "active_view", "active_page",
            "open_page_in_new_view", "activate_view", "activate_page", "swap_views",
            "close_view", "set_view_zoomed", "health_check",
        }
    ),
    CORE_DATA: frozenset(
        {"capture_view_data", "list_axes", "register_derived_volume", "health_check"}
    ),
    CORE_SHELL: frozenset(
        {
            "contribute_slot", "contribute_region", "list_slots", "list_anchors",
            "register_command", "execute_command", "show_toast", "current_theme",
            "set_theme", "open_settings", "health_check",
        }
    ),
}


class StrictContractProxy:
    """只放行冻结契约方法的服务替身，模拟内核默认拒绝授权。"""

    __slots__ = ("_target", "_allowed", "_service_id")

    def __init__(self, service_id: str, target: Any) -> None:
        object.__setattr__(self, "_service_id", str(service_id))
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_allowed", _CONTRACT_METHODS[str(service_id)])

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._allowed:
            raise AttributeError(
                f"{self._service_id} 代理拒绝非契约方法：{name}"
            )
        return getattr(self._target, name)


class _ContractServicesPlugin(BandScopePlugin):
    def __init__(self, workspace: Any, data: Any, shell: Any = None) -> None:
        self.workspace = StrictContractProxy(CORE_WORKSPACE, workspace)
        self.data = StrictContractProxy(CORE_DATA, data)
        self.shell = StrictContractProxy(CORE_SHELL, shell) if shell is not None else None

    def activate(self, ctx: Any) -> None:
        ctx.register_service(CORE_WORKSPACE, self.workspace, version="2.0")
        ctx.register_service(CORE_DATA, self.data, version="2.0")
        if self.shell is not None:
            ctx.register_service(CORE_SHELL, self.shell, version="2.0")


class FakeDataService:
    """只实现 IDataService 契约方法的测试替身。"""

    def __init__(self) -> None:
        self._snapshots: Dict[Tuple[Optional[str], Optional[str]], DataSnapshot] = {}
        self._axes: Dict[str, Tuple[AxisSpec, ...]] = {}
        self.capture_calls: List[Tuple[Optional[str], Optional[str], str]] = []

    def set_snapshot(
        self,
        page_id: Optional[str],
        snapshot: DataSnapshot,
        *,
        view_id: Optional[str] = None,
    ) -> None:
        self._snapshots[(view_id, page_id)] = snapshot
        self._snapshots[(None, page_id)] = snapshot

    def set_axes(self, source_id: str, axes: Sequence[AxisSpec]) -> None:
        self._axes[str(source_id)] = tuple(axes)

    def capture_view_data(
        self,
        view_id: Optional[str] = None,
        page_id: Optional[str] = None,
        *,
        scope: str = "displayed_current",
        include_source_transforms: bool = True,
    ) -> DataSnapshot:
        self.capture_calls.append((view_id, page_id, str(scope)))
        snapshot = self._snapshots.get((view_id, page_id))
        if snapshot is None:
            snapshot = self._snapshots.get((None, page_id))
        if snapshot is None:
            raise KeyError(f"没有登记的合成快照：view={view_id!r}, page={page_id!r}")
        return snapshot

    def list_axes(self, source_id: str) -> Sequence[AxisSpec]:
        return tuple(self._axes.get(str(source_id), ()))

    def register_derived_volume(self, result: Any, *, activate: bool = False) -> Any:
        raise NotImplementedError("crop_selection tests do not register derived volumes")

    def health_check(self) -> bool:
        return True


class FakeWorkspaceService:
    """只实现 IWorkspaceService 契约方法的测试替身（含聚焦模拟）。"""

    def __init__(self) -> None:
        self._pages: Dict[str, PageRecord] = {}
        self._page_order: List[str] = []
        self._views: Dict[str, ViewRecord] = {}
        self._view_order: List[str] = []
        self._active_view_id: Optional[str] = None
        self._counter = 0
        self.create_calls: List[Dict[str, Any]] = []
        self.activate_view_calls: List[str] = []

    # -- 测试装配辅助（非契约） --
    def register_page(self, page: PageRecord, *, view_id: str, focused: bool = True) -> ViewRecord:
        self._pages[page.page_id] = page
        self._page_order.append(page.page_id)
        view = ViewRecord(
            view_id=str(view_id),
            slot_index=len(self._view_order),
            view_state=ViewState.BOUND,
            page_id=page.page_id,
            source_id=page.source_id,
            is_focused=bool(focused),
            is_zoomed=False,
        )
        self._views[str(view_id)] = view
        self._view_order.append(str(view_id))
        if focused or self._active_view_id is None:
            self._active_view_id = str(view_id)
            self._sync_focus_flags()
        return view

    def attach_existing_page(
        self, page_id: str, view_id: str, *, focused: bool = True
    ) -> ViewRecord:
        page = self._pages[str(page_id)]
        view = ViewRecord(
            view_id=str(view_id),
            slot_index=len(self._view_order),
            view_state=ViewState.BOUND,
            page_id=page.page_id,
            source_id=page.source_id,
            is_focused=bool(focused),
            is_zoomed=False,
        )
        self._views[str(view_id)] = view
        self._view_order.append(str(view_id))
        if focused or self._active_view_id is None:
            self._active_view_id = str(view_id)
            self._sync_focus_flags()
        return view

    def add_empty_view(self, view_id: str, *, focused: bool = True) -> ViewRecord:
        view = ViewRecord(
            view_id=str(view_id),
            slot_index=len(self._view_order),
            view_state=ViewState.EMPTY,
            page_id=None,
            source_id=None,
            is_focused=bool(focused),
            is_zoomed=False,
        )
        self._views[str(view_id)] = view
        self._view_order.append(str(view_id))
        if focused or self._active_view_id is None:
            self._active_view_id = str(view_id)
            self._sync_focus_flags()
        return view

    def _sync_focus_flags(self) -> None:
        for view_id, view in list(self._views.items()):
            self._views[view_id] = ViewRecord(
                view_id=view.view_id,
                slot_index=view.slot_index,
                view_state=view.view_state,
                page_id=view.page_id,
                source_id=view.source_id,
                is_focused=(view_id == self._active_view_id),
                is_zoomed=view.is_zoomed,
            )

    def _record(self, view_id: str) -> ViewRecord:
        return self._views[str(view_id)]

    def _unique_title(self, base: str) -> str:
        existing = {page.title for page in self._pages.values()}
        if base not in existing:
            return base
        index = 2
        while f"{base} ({index})" in existing:
            index += 1
        return f"{base} ({index})"

    def _new_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    # -- 契约方法 --
    def open_empty_view(self, *, activate: bool = True) -> WorkspaceReceipt:
        view_id = self._new_id("view")
        view = ViewRecord(
            view_id=view_id,
            slot_index=len(self._view_order),
            view_state=ViewState.EMPTY,
            page_id=None,
            source_id=None,
            is_focused=False,
            is_zoomed=False,
        )
        self._views[view_id] = view
        self._view_order.append(view_id)
        if activate:
            self._active_view_id = view_id
            self._sync_focus_flags()
        return WorkspaceReceipt(True, "ok", "", view_id=view_id, view_opened=True, focused=bool(activate))

    def attach_page_to_view(self, view_id: str, page_id: str, *, activate: bool = True) -> WorkspaceReceipt:
        view = self._views.get(str(view_id))
        page = self._pages.get(str(page_id))
        if view is None or page is None:
            return WorkspaceReceipt(False, "view_not_found", "view or page missing")
        self._views[view.view_id] = ViewRecord(
            view_id=view.view_id,
            slot_index=view.slot_index,
            view_state=ViewState.BOUND,
            page_id=page.page_id,
            source_id=page.source_id,
            is_focused=view.is_focused,
            is_zoomed=view.is_zoomed,
        )
        if activate:
            self._active_view_id = view.view_id
            self._sync_focus_flags()
        return WorkspaceReceipt(
            True, "ok", "", source_id=page.source_id, page_id=page.page_id,
            view_id=view.view_id, page_registered=True, view_opened=False,
            focused=bool(activate),
        )

    def duplicate_page(self, page_id: Optional[str] = None, **kwargs: Any) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used in crop tests")

    def create_page(
        self,
        page_kind: str,
        *,
        source_id: Optional[str] = None,
        parent_page_id: Optional[str] = None,
        params: Optional[Mapping[str, Any]] = None,
        title: str = "",
        open_view: bool = False,
        activate: bool = False,
        target_view_id: Optional[str] = None,
    ) -> WorkspaceReceipt:
        self.create_calls.append(
            {
                "page_kind": page_kind,
                "source_id": source_id,
                "parent_page_id": parent_page_id,
                "params": copy.deepcopy(dict(params or {})),
                "title": title,
                "open_view": bool(open_view),
                "activate": bool(activate),
                "target_view_id": target_view_id,
            }
        )
        page_id = self._new_id("page")
        final_title = self._unique_title(str(title or page_kind))
        page = PageRecord(
            page_id=page_id,
            source_id=source_id,
            parent_page_id=parent_page_id,
            page_kind=str(page_kind),
            owner_plugin_id="probe.pages",
            title=final_title,
            provenance={"params": copy.deepcopy(dict(params or {}))},
        )
        self._pages[page_id] = page
        self._page_order.append(page_id)
        view_id: Optional[str] = None
        view_opened = False
        focused = False
        if target_view_id is not None and target_view_id in self._views:
            view_id = str(target_view_id)
            self.attach_page_to_view(view_id, page_id, activate=activate)
            focused = bool(activate)
        elif open_view:
            view_id = self._new_id("view")
            view = ViewRecord(
                view_id=view_id,
                slot_index=len(self._view_order),
                view_state=ViewState.BOUND,
                page_id=page_id,
                source_id=source_id,
                is_focused=False,
                is_zoomed=False,
            )
            self._views[view_id] = view
            self._view_order.append(view_id)
            view_opened = True
            if activate:
                self._active_view_id = view_id
                self._sync_focus_flags()
                focused = True
        elif activate:
            if self._active_view_id is not None and self._active_view_id in self._views:
                view = self._views[self._active_view_id]
                if view.page_id is None:
                    view_id = view.view_id
                    self.attach_page_to_view(view_id, page_id, activate=True)
                    focused = True
        self.create_calls[-1].update(
            page_id=page_id, view_id=view_id, view_opened=view_opened, focused=focused
        )
        return WorkspaceReceipt(
            True,
            "ok",
            "",
            source_id=source_id,
            page_id=page_id,
            view_id=view_id,
            page_registered=True,
            view_opened=view_opened,
            focused=focused,
        )

    def list_sources(self) -> Sequence[Any]:
        return ()

    def active_source_id(self) -> Optional[str]:
        page = self.active_page()
        return page.source_id if page is not None else None

    def switch_source(self, source_id: str) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "source_not_found", "not used")

    def list_pages(self, source_id: Optional[str] = None) -> Sequence[PageRecord]:
        pages = [self._pages[pid] for pid in self._page_order if pid in self._pages]
        if source_id is None:
            return tuple(pages)
        return tuple(page for page in pages if page.source_id == source_id)

    def get_page(self, page_id: str) -> Optional[PageRecord]:
        return self._pages.get(str(page_id))

    def rename_page(self, page_id: str, title: str) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used")

    def delete_page(self, page_id: str) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used")

    def list_views(self) -> Sequence[ViewRecord]:
        return tuple(self._views[vid] for vid in self._view_order if vid in self._views)

    @property
    def active_view_id(self) -> Optional[str]:
        return self._active_view_id

    def active_view(self) -> Optional[ViewRecord]:
        if self._active_view_id is None:
            return None
        return self._views.get(self._active_view_id)

    def active_page(self) -> Optional[PageRecord]:
        view = self.active_view()
        if view is None or view.page_id is None:
            return None
        return self._pages.get(view.page_id)

    def open_page_in_new_view(self, page_id: str, *, activate: bool = True) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used")

    def activate_view(self, view_id: str) -> WorkspaceReceipt:
        if str(view_id) not in self._views:
            return WorkspaceReceipt(False, "view_not_found", "view missing")
        self.activate_view_calls.append(str(view_id))
        self._active_view_id = str(view_id)
        self._sync_focus_flags()
        view = self._views[str(view_id)]
        return WorkspaceReceipt(
            True, "ok", "", view_id=str(view_id), page_id=view.page_id,
            source_id=view.source_id, focused=True,
        )

    def activate_page(self, page_id: str) -> WorkspaceReceipt:
        page = self._pages.get(str(page_id))
        if page is None:
            return WorkspaceReceipt(False, "page_not_found", "page missing")
        for view in self.list_views():
            if view.page_id == page.page_id:
                return self.activate_view(view.view_id)
        return WorkspaceReceipt(False, "view_not_open", "page not open")

    def swap_views(self, view_a: str, view_b: str) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used")

    def close_view(self, view_id: str) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used")

    def set_view_zoomed(self, view_id: str, zoomed: bool) -> WorkspaceReceipt:
        return WorkspaceReceipt(False, "invalid_params", "not used")

    def health_check(self) -> bool:
        return True


class FakeShellService:
    """最小外壳契约替身：记录命令注册与提示。"""

    def __init__(self, workspace: FakeWorkspaceService) -> None:
        self._workspace = workspace
        self.commands: Dict[str, Any] = {}
        self.toasts: List[Tuple[str, str]] = []
        self._theme = "light"

    def contribute_slot(self, contribution: Any) -> Any:
        from bandscope.contracts.plugin import noop_disposable

        return noop_disposable()

    def contribute_region(self, contribution: Any) -> Any:
        from bandscope.contracts.plugin import noop_disposable

        return noop_disposable()

    def list_slots(self) -> Sequence[str]:
        return ("canvas.floating_toolbar", "canvas.context_menu")

    def list_anchors(self, slot_id: Optional[str] = None) -> Sequence[str]:
        return ()

    def register_command(self, command_id: str, title: str, handler: Any, *, shortcut: str = "", when: Any = None) -> Any:
        from bandscope.contracts.plugin import noop_disposable

        self.commands[str(command_id)] = handler
        return noop_disposable()

    def execute_command(self, command_id: str, **kwargs: Any) -> CommandReceipt:
        handler = self.commands.get(str(command_id))
        if handler is None:
            return CommandReceipt(False, "unknown_command", str(command_id))
        try:
            result = handler(**kwargs) if kwargs else handler()
        except Exception as exc:
            return CommandReceipt(False, "command_failed", str(exc))
        return CommandReceipt(True, "ok", "", result)

    def show_toast(self, level: str, message: str, *, action_label: str = "", action_callback: Any = None) -> None:
        self.toasts.append((str(level), str(message)))

    def current_theme(self) -> str:
        return self._theme

    def set_theme(self, name: str) -> None:
        self._theme = str(name)

    def open_settings(self, page_id: str = "") -> None:
        return None

    def health_check(self) -> bool:
        return True


# --------------------------------------------------------------------------- 装配

class CropFixture:
    """把真实 `builtin.canvas`、本插件与契约替身服务装到 HarnessKernel 上。"""

    def __init__(self, *, with_shell: bool = False) -> None:
        self.app = ensure_app()
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.workspace = FakeWorkspaceService()
        self.data = FakeDataService()
        self.shell = FakeShellService(self.workspace) if with_shell else None
        self.services_instance = self.kernel.activate(
            _ContractServicesPlugin(self.workspace, self.data, self.shell),
            plugin_id="test.crop_services",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.models: Dict[str, Any] = {}
        self.providers = [
            FakePageProvider(
                "probe:map2d",
                surface_kind="2d",
                model_factory=lambda page: self.models.get(page.page_id),
                requires_source=True,
            ),
            FakePageProvider(
                "probe:volume3d",
                surface_kind="3d",
                model_factory=lambda page: self.models.get(page.page_id),
                requires_source=True,
            ),
        ]
        self.pages_instance = self.kernel.activate(
            ContribPlugin(page_types=self.providers),
            plugin_id="probe.pages",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        from bandscope.builtin.crop_selection.entry import CropSelectionPlugin

        self.plugin = CropSelectionPlugin()
        self.plugin_instance = self.kernel.activate(
            self.plugin, plugin_id="builtin.crop_selection"
        )
        self.plugin_ctx = self.plugin_instance.context
        self.manager = self.plugin._manager
        # 完整轴由各测试页面在 add_view 时按合成快照登记。

    def close(self) -> None:
        try:
            self.kernel.shutdown()
        except Exception:
            pass

    @contextmanager
    def as_plugin(self):
        from bandscope.kernel.caller import caller_scope

        with caller_scope("builtin.crop_selection", context=self.plugin_ctx):
            yield

    # ---- 页面与视图装配 ----
    def add_view(
        self,
        view_id: str,
        page_id: str,
        *,
        kind: str = "2d",
        page_kind: str = "probe:map2d",
        snapshot: Optional[DataSnapshot] = None,
        surface_model: Optional[DataSnapshot] = None,
        params: Optional[Mapping[str, Any]] = None,
        source_id: str = "synth-source",
        title: str = "源页",
        focused: bool = True,
        attach: bool = True,
    ) -> PageRecord:
        page = PageRecord(
            page_id=str(page_id),
            source_id=source_id,
            parent_page_id=None,
            page_kind=str(page_kind),
            owner_plugin_id="probe.pages",
            title=str(title),
            provenance={"params": copy.deepcopy(dict(params or {}))},
        )
        self.workspace.register_page(page, view_id=view_id, focused=focused)
        if snapshot is None:
            snapshot = (
                make_map_snapshot()
                if kind == "2d"
                else make_volume_snapshot()
            )
        if surface_model is None:
            surface_model = (
                surface_map_model(page.page_id, snapshot)
                if kind == "2d"
                else snapshot
            )
        self.models[page.page_id] = surface_model
        self.data.set_axes(str(source_id), axes_for_snapshot(snapshot))
        self.data.set_snapshot(page.page_id, snapshot, view_id=None)
        self.data.set_snapshot(page.page_id, snapshot, view_id=view_id)
        if attach:
            self.canvas.attach_view(str(view_id), page, None)
        return page

    def add_map_view(self, view_id: str, page_id: str, **kwargs: Any) -> PageRecord:
        return self.add_view(view_id, page_id, kind="2d", page_kind="probe:map2d", **kwargs)

    def add_volume_view(self, view_id: str, page_id: str, **kwargs: Any) -> PageRecord:
        kwargs.setdefault("source_id", "synth-3d")
        return self.add_view(view_id, page_id, kind="3d", page_kind="probe:volume3d", **kwargs)

    # ---- 工具与事件 ----
    def activate_tool(self, view_id: str, tool_id: str) -> bool:
        with self.as_plugin():
            return bool(self.canvas.activate_tool(view_id, tool_id))

    def deactivate_tool(self, view_id: str, reason: str = "esc") -> None:
        with self.as_plugin():
            self.canvas.deactivate_tool(view_id, reason=reason)

    def active_tool(self, view_id: str) -> Any:
        return self.canvas.active_tool(view_id)

    def layers(self, view_id: str) -> List[Any]:
        try:
            return list(self.canvas._overlays.overlays(view_id))
        except Exception:
            return []

    def dispatch(self, view_id: str, event: Any) -> EventAction:
        controller = self.canvas._views[view_id].controller
        with self.as_plugin():
            return controller.dispatch_pointer(event)

    def surface(self, view_id: str) -> Any:
        return self.canvas._views[view_id].surface

    def pointer_2d(
        self,
        view_id: str,
        page_id: str,
        phase: str,
        *,
        data_xy: Optional[Tuple[float, float]] = None,
        viewport_xy: Tuple[float, float] = (100.0, 100.0),
        button: str = "left",
        modifiers: Iterable[str] = (),
        tolerance: Tuple[float, float] = (0.05, 0.05),
        hit_overlay_id: Optional[str] = None,
        hit_handle_id: Optional[str] = None,
    ) -> PointerEvent2D:
        return PointerEvent2D(
            view_id=str(view_id),
            page_id=str(page_id),
            phase=str(phase),
            button=str(button),
            modifiers=frozenset(modifiers),
            viewport_xy=(float(viewport_xy[0]), float(viewport_xy[1])),
            data_xy=None if data_xy is None else (float(data_xy[0]), float(data_xy[1])),
            in_axes=bool(data_xy is not None),
            pixel_tolerance_data=(float(tolerance[0]), float(tolerance[1])),
            hit_overlay_id=hit_overlay_id,
            hit_handle_id=hit_handle_id,
        )

    def pointer_3d(
        self,
        view_id: str,
        page_id: str,
        phase: str,
        *,
        data_xyz: Optional[Tuple[float, float, float]] = None,
        viewport_xy: Tuple[float, float] = (400.0, 300.0),
        button: str = "left",
        modifiers: Iterable[str] = (),
        hit_overlay_id: Optional[str] = None,
        hit_handle_id: Optional[str] = None,
        display_scope: str = "static_3d",
        frame_index: Optional[int] = None,
        time_interval: Optional[Tuple[float, float]] = None,
    ) -> PointerEvent3D:
        entry = None if data_xyz is None else (float(data_xyz[0]), float(data_xyz[1]), float(data_xyz[2]))
        ray = RaySegment3D(
            origin_world=(0.0, 0.0, 10.0),
            direction_world=(0.0, 0.0, -1.0),
            entry_world=(0.0, 0.0, 0.0) if entry is not None else None,
            exit_world=(0.0, 0.0, 0.0) if entry is not None else None,
            entry_data=entry,
            exit_data=entry,
        )
        return PointerEvent3D(
            view_id=str(view_id),
            page_id=str(page_id),
            phase=str(phase),
            button=str(button),
            modifiers=frozenset(modifiers),
            viewport_xy=(float(viewport_xy[0]), float(viewport_xy[1])),
            ray=ray,
            hit_overlay_id=hit_overlay_id,
            hit_handle_id=hit_handle_id,
            hit_world_xyz=None,
            display_scope=display_scope,  # type: ignore[arg-type]
            frame_index=frame_index,
            time_interval=time_interval,
        )

    # ---- 常用断言辅助 ----
    def overlay_ids(self, view_id: str) -> List[str]:
        ids = []
        for item in self.layers(view_id):
            value = getattr(item, "id", None) or getattr(item, "hit_id", None)
            if value is not None:
                ids.append(str(value))
        return ids

    def overlay_types(self, view_id: str) -> List[str]:
        return [type(item).__name__ for item in self.layers(view_id)]

    def overlay_by_id(self, view_id: str, item_id: str) -> Any:
        for item in self.layers(view_id):
            value = getattr(item, "id", None) or getattr(item, "hit_id", None)
            if value == item_id:
                return item
        return None

    def toolbar_contributions(self) -> Dict[str, Any]:
        return {
            item.item_id: item
            for item in self.kernel.contributions("ui.slot")
            if item.slot_id == "canvas.floating_toolbar"
        }

    def make_toolbar_widget(self, item_id: str, parent: Optional[QWidget] = None) -> QWidget:
        item = self.toolbar_contributions()[item_id]
        with self.as_plugin():
            return item.widget_factory(parent, self.plugin_ctx)


__all__ = [
    "CropFixture",
    "FakeDataService",
    "FakeShellService",
    "FakeWorkspaceService",
    "axes_for_snapshot",
    "full_axis_specs",
    "make_map_snapshot",
    "make_volume_snapshot",
    "surface_map_model",
]
