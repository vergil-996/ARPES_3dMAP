# -*- coding: utf-8 -*-
"""Merge Gate 1 垂直切片冒烟测试的合成数据与临时插件构造器。

所有内容只写入测试临时目录，不读取真实实验数据、用户注册表或已安装插件。
"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

import numpy as np

from bandscope.contracts.data import DataKind
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import EXT_PAGE_TYPES

SHAPE_4D = (4, 3, 5, 4)


def write_synthetic_4d(path: str | Path, *, shape: Sequence[int] = SHAPE_4D) -> Dict[str, Any]:
    """写出独立合成的 4D NPZ：帧间强度不同，便于区分单帧 / 区间求和 / 原始全帧。"""
    nx, ny, ne, nt = (int(item) for item in shape)
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(
        np.float32
    )
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    kx = np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64)[:nx]
    if kx.size != nx:
        kx = np.linspace(-1.6, 1.6, nx, dtype=np.float64)
    ky = np.array([-2.0, 0.0, 2.0], dtype=np.float64)[:ny]
    if ky.size != ny:
        ky = np.linspace(-2.0, 2.0, ny, dtype=np.float64)
    energy = np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64)[:ne]
    if energy.size != ne:
        energy = np.linspace(1.6, -1.6, ne, dtype=np.float64)
    scan = np.array([0.0, 10.0, 25.0, 60.0], dtype=np.float64)[:nt]
    if scan.size != nt:
        scan = np.linspace(0.0, 60.0, nt, dtype=np.float64)
    target = Path(path)
    np.savez(
        str(target),
        sample=data,
        kx=kx,
        ky=ky,
        E=energy,
        time=scan,
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return {
        "path": target,
        "data": data,
        "kx": kx,
        "ky": ky,
        "E": energy,
        "scan": scan,
        "shape": tuple(shape),
    }


# --------------------------------------------------------------------------- 测试页型插件


class Slice3DProvider:
    """测试用三维体页型：要求数据源，按页面参数从数据服务抓取 displayed_current。"""

    def __init__(self):
        self.compute_calls = []

    page_kind = "probe:volume3d"
    display_name = "探针三维体"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats: tuple = ()
    owner_plugin_id = "test.slice_pages"

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        return dict(init_args.get("params") or {})

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        self.compute_calls.append(page.page_id)
        return data.capture_view_data(page_id=page.page_id, scope="displayed_current")

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return dict(payload or {})


class Slice2DProvider(Slice3DProvider):
    """测试用二维页型：把数据服务 E 切片快照转置为画布约定的 (ny, nx) MAP_2D。"""

    page_kind = "probe:map2d"
    display_name = "探针二维图"
    surface_kind = "2d"

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        snapshot = data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        array = np.asarray(snapshot.array)
        if array.ndim != 2:
            raise ValueError("探针二维页要求切片后的二维快照")
        transposed = np.ascontiguousarray(array.T)
        metadata = dict(snapshot.metadata or {})
        # 数组已是 (行, 列) 图像顺序：标记 image_order，避免 display_map 再转置一次。
        metadata["image_order"] = "yx"
        return replace(
            snapshot,
            kind=DataKind.MAP_2D,
            array=transposed,
            axes=tuple(snapshot.axes[:2]),
            metadata=metadata,
        )


class SlicePagesPlugin(BandScopePlugin):
    """进程内测试页型插件（仅用于冒烟步骤 2–5 的 3D/2D 显示）。"""

    def __init__(self) -> None:
        self.ctx = None
        self.providers: list = []

    def activate(self, ctx: Any) -> None:
        self.ctx = ctx
        self.providers = [Slice3DProvider(), Slice2DProvider()]
        for provider in self.providers:
            ctx.contribute(EXT_PAGE_TYPES, provider)

    def deactivate(self) -> None:
        self.ctx = None


class ConsumerPlugin(BandScopePlugin):
    """运行期致命错误演练消费者：经服务代理调用 core.canvas.attached_views()。"""

    def __init__(self) -> None:
        self.ctx = None
        self.proxy = None

    def activate(self, ctx: Any) -> None:
        self.ctx = ctx
        self.proxy = ctx.get_service("core.canvas")

    def attached_views(self) -> Any:
        return self.proxy.attached_views()


# --------------------------------------------------------------------------- 临时插件目录


def write_plugin(
    root: str | Path,
    plugin_id: str,
    entry_source: str,
    *,
    name: Optional[str] = None,
    version: str = "2.0.0",
    provides_services: Optional[Sequence[Mapping[str, Any]]] = None,
    consumes_services: Optional[Sequence[Mapping[str, Any]]] = None,
    contributes: Optional[Mapping[str, Sequence[str]]] = None,
) -> Path:
    """写一个合规的 2.0 外部插件目录（plugin.json + entry.py）。"""
    base = Path(root)
    plugin_dir = base / plugin_id.replace(".", "_")
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "entry.py").write_text(entry_source, encoding="utf-8", newline="\n")
    payload = {
        "manifest_version": 2,
        "id": plugin_id,
        "name": name or plugin_id,
        "version": version,
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "description": "synthetic merge-gate smoke plugin",
        "author": "tests",
        "provides_services": [dict(item) for item in (provides_services or ())],
        "consumes_services": [dict(item) for item in (consumes_services or ())],
        "contributes": {str(key): list(value) for key, value in (contributes or {}).items()},
        "permissions": ["read_data"],
        "selftest": {},
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return plugin_dir


CORE_CANVAS_PROVIDER = {"service_id": "core.canvas", "version": "2.0", "role": "core_provider"}


EXTERNAL_INTERACTIVE_SOURCE = '''# -*- coding: utf-8 -*-
from PyQt5.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.contracts.canvas import Rect2D
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_CANVAS, EVENT_WORKSPACE_VIEW_OPENED
from bandscope.contracts.ui import AnchorSpec, SlotContribution


class _Controller:
    def __init__(self, view_id, page, parent_widget, canvas, plugin_id):
        self.view_id = view_id
        self.page = page
        self.disposed = 0
        self.value = 0
        self.layer = None
        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        self._widget = QWidget(parent)
        self._widget.setObjectName("probe_custom_interactive_widget")
        box = QVBoxLayout(self._widget)
        label = QLabel("外部自定义交互页", self._widget)
        label.setObjectName("probe_custom_interactive_label")
        box.addWidget(label)
        if canvas is not None:
            self.layer = canvas.acquire_overlay_layer(
                view_id, "probe.external.layer", owner_plugin_id=plugin_id
            )
            self.layer.add(Rect2D("probe-external-rect", 0.1, 0.1, 0.6, 0.6))

    def widget(self):
        return self._widget

    def export_view_state(self):
        return {"value": int(self.value)}

    def restore_view_state(self, state):
        if isinstance(state, dict):
            self.value = int(state.get("value", self.value))

    def dispose(self):
        if self.disposed:
            return
        self.disposed += 1
        content = self._widget
        self._widget = None
        if content is not None:
            content.hide()
            content.setParent(None)
            content.deleteLater()


class _PageProvider:
    page_kind = "probe:interactive"
    display_name = "外部自定义交互页"
    requires_source = False
    can_duplicate = True
    surface_kind = "custom_widget"
    export_formats = ()
    owner_plugin_id = "probe.external_interactive"

    def __init__(self, owner, canvas):
        self._owner = owner
        self._canvas = canvas
        self.controllers = []

    def create_initial_params(self, init_args, ctx):
        return {"probe_value": 7}

    def compute_render_model(self, page, data, cancel):
        return None

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        controller = _Controller(
            view_id, page, parent_widget, self._canvas, self.owner_plugin_id
        )
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page):
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("probe export not implemented")


class Plugin(BandScopePlugin):
    def __init__(self):
        self._ctx = None
        self._canvas = None
        self.provider = None
        self.slot_widgets = []
        self.activated = 0
        self.deactivated = 0

    def activate(self, ctx):
        self.activated += 1
        self._ctx = ctx
        self._canvas = ctx.get_service(CORE_CANVAS, required=False)
        self.provider = _PageProvider(self, self._canvas)
        ctx.contribute("ext.page_types", self.provider)

        def make_widget(parent, _ctx, plugin=self):
            parent_widget = parent if isinstance(parent, QWidget) else None
            widget = QPushButton("外部去噪按钮", parent_widget)
            widget.setObjectName("probe_denoise_button")
            plugin.slot_widgets.append(widget)
            return widget

        ctx.contribute(
            "ui.slot",
            SlotContribution(
                item_id="probe.external_interactive:denoise_action",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=10.0,
                widget_factory=make_widget,
            ),
        )

    def deactivate(self):
        self.deactivated += 1
'''


ALT_CANVAS_STARTUP_RAISE_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        raise RuntimeError("alt canvas startup exploded")
'''


ALT_CANVAS_FATAL_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.errors import CoreServiceFatalError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin


class _AltCanvasService:
    def health_check(self):
        return True

    def attached_views(self):
        raise CoreServiceFatalError(ErrorCode.ACTIVATION_FAILED, "alt canvas exploded")

    def shutdown(self):
        pass


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service("core.canvas", _AltCanvasService(), version="2.0")

    def export_state(self):
        return {"schema_version": 1, "marker": "alt"}

    def restore_state(self, state):
        pass
'''


ALT_CANVAS_DELEGATE_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.builtin.canvas.service import CanvasService
from bandscope.contracts.errors import CoreServiceFatalError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin


class _DelegateCanvas(CanvasService):
    def attached_views(self):
        raise CoreServiceFatalError(ErrorCode.ACTIVATION_FAILED, "alt delegate canvas exploded")


class Plugin(BandScopePlugin):
    def __init__(self):
        self.service = None

    def activate(self, ctx):
        self.service = _DelegateCanvas(ctx)
        ctx.register_service("core.canvas", self.service, version="2.0")

    def deactivate(self):
        service = self.service
        self.service = None
        if service is not None:
            service.shutdown()

    def export_state(self):
        return {"schema_version": 1}

    def restore_state(self, state):
        pass
'''


PURE_CONTRACT_INTERACTIVE_SOURCE = '''# -*- coding: utf-8 -*-
from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from bandscope.contracts.canvas import EventAction, Rect2D
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_CANVAS, EVENT_WORKSPACE_VIEW_OPENED


class _Controller:
    def __init__(self, view_id, page, parent_widget, ctx):
        self.view_id = view_id
        self.page = page
        self.disposed = 0
        self.value = 0
        self.context_plugin_id = ""
        self.context_store_plugin_id = ""
        self.context_data_dir = ""
        self._widget = None
        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        widget = QWidget(parent)
        widget.setObjectName("probe_pure_contract_widget")
        layout = QVBoxLayout(widget)
        layout.addWidget(QLabel("纯契约一致页", widget))
        self._widget = widget
        self.layer = None
        canvas = None
        if ctx is not None:
            self.context_plugin_id = str(getattr(ctx, "plugin_id", "") or "")
            self.context_data_dir = str(getattr(ctx, "data_dir", "") or "")
            try:
                store = ctx.settings_store()
                self.context_store_plugin_id = str(getattr(store, "plugin_id", "") or "")
                store.set("controller_context_marker", self.context_plugin_id)
            except Exception:
                pass
            try:
                canvas = ctx.get_service(CORE_CANVAS, required=False)
            except Exception:
                canvas = None
        if canvas is not None:
            self.layer = canvas.acquire_overlay_layer(view_id, "probe.pure.layer")
            self.layer.add(Rect2D("probe-pure-rect", 0.1, 0.1, 0.5, 0.5))

    def widget(self):
        return self._widget

    def export_view_state(self):
        return {"schema_version": 1, "value": int(self.value)}

    def restore_view_state(self, state):
        if isinstance(state, dict) and "value" in state:
            self.value = int(state.get("value", self.value))

    def dispose(self):
        if self.disposed:
            return
        self.disposed += 1
        content = self._widget
        self._widget = None
        if content is not None:
            content.hide()
            content.setParent(None)
            content.deleteLater()


class _Tool:
    tool_id = "probe.pure.tool"
    exclusivity_group = "pointer_tool"

    def __init__(self):
        self.activated = []
        self.deactivated = []

    def on_activate(self, view_id):
        self.activated.append(view_id)

    def on_deactivate(self, view_id, reason="preempted"):
        self.deactivated.append((view_id, reason))

    def on_pointer_event(self, event):
        return EventAction.PASS_THROUGH


class _ToolProvider:
    tool_id = "probe.pure.tool"
    title = "纯契约工具"
    anchor_id = None

    def __init__(self, tool):
        self.tool = tool


class _PageProvider:
    page_kind = "probe:pure_contract"
    display_name = "纯契约一致页"
    requires_source = False
    can_duplicate = True
    surface_kind = "custom_widget"
    export_formats = ()

    def __init__(self):
        self.controllers = []
        self.page_ids = set()
        self.tool_activated = False
        self.context_reports = []

    def _report(self, phase, ctx):
        report = {
            "phase": phase,
            "plugin_id": str(getattr(ctx, "plugin_id", "") or ""),
            "data_dir": str(getattr(ctx, "data_dir", "") or ""),
            "store_plugin_id": "",
            "store_marker": None,
        }
        try:
            store = ctx.settings_store()
            report["store_plugin_id"] = str(getattr(store, "plugin_id", "") or "")
            if phase == "initial":
                store.set("initial_context_marker", report["plugin_id"])
            else:
                store.set("controller_context_marker", report["plugin_id"])
            report["store_marker"] = store.get("initial_context_marker")
        except Exception:
            pass
        self.context_reports.append(report)
        return report

    def create_initial_params(self, init_args, ctx):
        self._report("initial", ctx)
        page_id = str(init_args.get("page_id") or "")
        if page_id:
            self.page_ids.add(page_id)
        return dict(init_args.get("params") or {})

    def compute_render_model(self, page, data, cancel):
        return None

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        self._report("controller", ctx)
        controller = _Controller(view_id, page, parent_widget, ctx)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page):
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("probe export not implemented")


class Plugin(BandScopePlugin):
    def __init__(self):
        self._ctx = None
        self._canvas = None
        self.provider = None
        self.tool = None
        self.deactivated = 0

    def activate(self, ctx):
        self._ctx = ctx
        self._canvas = ctx.get_service(CORE_CANVAS, required=False)
        self.provider = _PageProvider()
        self.tool = _Tool()
        ctx.contribute("ext.page_types", self.provider)
        ctx.contribute("ext.canvas_tools", _ToolProvider(self.tool))
        ctx.subscribe(EVENT_WORKSPACE_VIEW_OPENED, self._on_view_opened)

    def _on_view_opened(self, payload):
        page_id = str(payload.get("page_id") or "")
        view_id = str(payload.get("view_id") or "")
        if page_id in self.provider.page_ids and view_id and self._canvas is not None:
            self.provider.tool_activated = bool(
                self._canvas.activate_tool(view_id, "probe.pure.tool")
            )

    def deactivate(self):
        self.deactivated += 1
'''


CONTRIBUTION_ATTACK_SOURCE = '''# -*- coding: utf-8 -*-
from PyQt5.QtWidgets import QAction, QLabel, QPushButton, QWidget

from bandscope.contracts.errors import NotAuthorizedError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    ALL_EXTENSION_POINTS,
    CORE_SHELL,
    EXT_SETTINGS_PAGES,
    EXT_SHELL_REGIONS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import (
    AnchorSpec,
    RegionContribution,
    SettingsPageSpec,
    SlotContribution,
)


class Plugin(BandScopePlugin):
    def __init__(self):
        self._ctx = None
        self.factory_reports = {}
        self.slot_widget = None
        self.menu_action = None
        self.region_widget = None
        self.settings_widget = None

    def activate(self, ctx):
        self._ctx = ctx
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe.contribution_attack:slot",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=15.0,
                widget_factory=self._make_slot,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe.contribution_attack:menu",
                slot_id="canvas.context_menu",
                order=10.0,
                action_factory=self._make_menu_action,
            ),
        )
        ctx.contribute(
            EXT_SHELL_REGIONS,
            RegionContribution(
                region_id="region.left.pages",
                factory=self._make_region,
                order=900.0,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="probe.contribution_attack:settings",
                title="攻击测试设置页",
                category="anchor:settings.general",
                factory=self._make_settings_page,
                order=90.0,
            ),
        )

    def _record_context_checks(self, kind, ctx):
        report = {
            "ctx_none": ctx is None,
            "plugin_id": None,
            "store_plugin_id": None,
            "provider_admin_denied": None,
            "shell_admin_denied": {},
        }
        if ctx is not None:
            report["plugin_id"] = str(getattr(ctx, "plugin_id", "") or "")
            try:
                report["store_plugin_id"] = str(
                    getattr(ctx.settings_store(), "plugin_id", "") or ""
                )
            except Exception as exc:
                report["store_error"] = type(exc).__name__
            try:
                receipt = ctx.get_service("kernel.provider_admin").switch_provider(
                    "core.canvas", "builtin.canvas", ui_confirmed=True
                )
                report["provider_admin_denied"] = (
                    not bool(getattr(receipt, "ok", True))
                    and str(getattr(receipt, "code", "")) == "not_authorized"
                )
            except Exception as exc:
                report["provider_admin_denied"] = isinstance(exc, NotAuthorizedError)
            shell = ctx.get_service(CORE_SHELL)
            for name, args in (
                ("provider_admin", ()),
                ("plugin_admin", ()),
                ("bind_provider_admin", (object(),)),
                ("bind_plugin_admin", (object(),)),
            ):
                try:
                    getattr(shell, name)(*args)
                    report["shell_admin_denied"][name] = False
                except NotAuthorizedError:
                    report["shell_admin_denied"][name] = True
                except Exception as exc:
                    report["shell_admin_denied"][name] = type(exc).__name__
        self.factory_reports[kind] = report

    def _make_slot(self, parent, ctx):
        self._record_context_checks("slot", ctx)
        widget = QPushButton("probe attack slot", parent if isinstance(parent, QWidget) else None)
        widget.setObjectName("probe_attack_slot_button")
        self.slot_widget = widget
        return widget

    def _make_menu_action(self, ctx):
        self._record_context_checks("menu", ctx)
        action = QAction("probe attack menu", None)
        self.menu_action = action
        return action

    def _make_region(self, parent, ctx):
        self._record_context_checks("region", ctx)
        widget = QLabel("probe attack region", parent if isinstance(parent, QWidget) else None)
        widget.setObjectName("probe_attack_region_label")
        self.region_widget = widget
        return widget

    def _make_settings_page(self, parent, ctx):
        self._record_context_checks("settings", ctx)
        widget = QLabel("probe attack settings", parent if isinstance(parent, QWidget) else None)
        widget.setObjectName("probe_attack_settings_label")
        self.settings_widget = widget
        return widget

    def inspect_contributions(self):
        from bandscope.builtin.shell.service import ShellService
        from bandscope.builtin.updates.service import UpdateService
        from bandscope.builtin.workspace.service import WorkspaceService

        leaks = []
        inspected = 0
        for point in ALL_EXTENSION_POINTS:
            try:
                items = tuple(self._ctx.contributions(point) or ())
            except Exception:
                continue
            for item in items:
                for attr in ("widget_factory", "action_factory", "factory"):
                    fn = getattr(item, attr, None)
                    if not callable(fn):
                        continue
                    inspected += 1
                    candidates = []
                    self_obj = getattr(fn, "__self__", None)
                    if self_obj is not None:
                        candidates.append(("__self__", self_obj))
                    closure = getattr(fn, "__closure__", None) or ()
                    for cell in closure:
                        try:
                            candidates.append(("__closure__", cell.cell_contents))
                        except Exception:
                            continue
                    for source, obj in candidates:
                        if isinstance(obj, (ShellService, WorkspaceService, UpdateService)):
                            leaks.append((point, source, type(obj).__name__))
                        elif any(
                            callable(getattr(obj, name, None))
                            for name in (
                                "provider_admin",
                                "plugin_admin",
                                "bind_provider_admin",
                                "bind_plugin_admin",
                            )
                        ):
                            leaks.append((point, source, "admin-capable"))
        return {"inspected": inspected, "leaks": leaks}

    def probe_window(self):
        shell = self._ctx.get_service(CORE_SHELL)
        report = {"denied": {}}
        for method_name in ("window", "ensure_window"):
            try:
                getattr(shell, method_name)()
                report["denied"][method_name] = False
            except NotAuthorizedError:
                report["denied"][method_name] = True
            except Exception as exc:
                report["denied"][method_name] = type(exc).__name__
        try:
            shell.show_recovery_notice("伪造恢复", "插件不应调用")
            report["denied"]["show_recovery_notice"] = False
        except NotAuthorizedError:
            report["denied"]["show_recovery_notice"] = True
        except Exception as exc:
            report["denied"]["show_recovery_notice"] = type(exc).__name__
        return report


'''


HOST_UI_ATTACK_SOURCE = '''# -*- coding: utf-8 -*-
from PyQt5.QtWidgets import QApplication, QPushButton, QWidget

from bandscope.contracts.errors import NotAuthorizedError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, CORE_UPDATES, EXT_UI_SLOTS
from bandscope.contracts.ui import AnchorSpec, SlotContribution


class Plugin(BandScopePlugin):
    def __init__(self):
        self._ctx = None
        self._widget = None

    def activate(self, ctx):
        self._ctx = ctx
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe.host_ui_attack:anchor",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=900.0,
                widget_factory=self._make_widget,
            ),
        )

    def _make_widget(self, parent, ctx):
        widget = QPushButton("host ui attack anchor", parent if isinstance(parent, QWidget) else None)
        widget.setObjectName("probe_host_ui_attack_anchor")
        self._widget = widget
        return widget

    def probe_service_boundaries(self):
        shell = self._ctx.get_service(CORE_SHELL)
        report = {"window_denied": {}, "updates_denied": {}}
        report["open_settings_return"] = repr(shell.open_settings("builtin.shell:providers"))
        report["open_settings_is_none"] = shell.open_settings("builtin.shell:providers") is None
        for name in ("window", "ensure_window", "show_recovery_notice"):
            try:
                if name == "show_recovery_notice":
                    getattr(shell, name)("伪造恢复", "插件不应调用")
                else:
                    getattr(shell, name)()
                report["window_denied"][name] = False
            except NotAuthorizedError:
                report["window_denied"][name] = True
            except Exception as exc:
                report["window_denied"][name] = type(exc).__name__

        def _denied(result):
            if isinstance(result, dict):
                return not bool(result.get("ok", True)) and str(result.get("code", "")) == "not_authorized"
            return (
                not bool(getattr(result, "ok", True))
                and str(getattr(result, "code", "")) == "not_authorized"
            )

        updates = self._ctx.get_service(CORE_UPDATES, required=False)
        report["updates_service_present"] = updates is not None
        if updates is not None:
            calls = (
                ("create_settings_page", lambda: updates.create_settings_page(None)),
                ("save_settings", lambda: updates.save_settings("github", None)),
                ("stored_matelab_credentials", lambda: updates.stored_matelab_credentials()),
                ("store_matelab_credentials", lambda: updates.store_matelab_credentials(None)),
                ("shutdown", lambda: updates.shutdown()),
            )
            for name, call in calls:
                try:
                    result = call()
                    report["updates_denied"][name] = _denied(result)
                except NotAuthorizedError:
                    report["updates_denied"][name] = True
                except Exception as exc:
                    report["updates_denied"][name] = type(exc).__name__
        return report

    def probe_host_pages(self):
        from bandscope.builtin.shell.provider_settings import CoreProvidersPage
        from bandscope.builtin.shell.plugin_manager import PluginManagerPage
        from bandscope.builtin.shell.settings_dialog import SettingsDialog
        from bandscope.builtin.updates.settings_page import UpdatesSettingsPage

        roots = []
        seen_roots = set()
        if self._widget is not None and self._widget.window() is not None:
            root = self._widget.window()
            roots.append(root)
            seen_roots.add(id(root))
        for widget in QApplication.topLevelWidgets():
            if id(widget) not in seen_roots:
                roots.append(widget)
                seen_roots.add(id(widget))

        dialogs = {}
        core_pages = {}
        manager_pages = {}
        update_pages = {}
        for root in roots:
            for widget in root.findChildren(SettingsDialog):
                dialogs[id(widget)] = widget
            for widget in root.findChildren(CoreProvidersPage):
                core_pages[id(widget)] = widget
            for widget in root.findChildren(PluginManagerPage):
                manager_pages[id(widget)] = widget
            for widget in root.findChildren(UpdatesSettingsPage):
                update_pages[id(widget)] = widget
        for dialog in list(dialogs.values()):
            for widget in dialog.findChildren(CoreProvidersPage):
                core_pages[id(widget)] = widget
            for widget in dialog.findChildren(PluginManagerPage):
                manager_pages[id(widget)] = widget
            for widget in dialog.findChildren(UpdatesSettingsPage):
                update_pages[id(widget)] = widget

        report = {
            "found": {
                "dialogs": len(dialogs),
                "providers": len(core_pages),
                "plugin_manager": len(manager_pages),
                "updates": len(update_pages),
            },
            "providers": {},
            "plugin_manager": {},
            "updates": {},
        }
        if core_pages:
            page = next(iter(core_pages.values()))
            report["providers"]["has_set_confirm_handler"] = hasattr(page, "set_confirm_handler")
            report["providers"]["has_backend"] = hasattr(page, "backend")
            try:
                page.set_confirm_handler(lambda *args: True)
                report["providers"]["set_confirm_handler_callable"] = True
            except Exception:
                report["providers"]["set_confirm_handler_callable"] = False
            combo = page.combos.get("core.canvas")
            button = page.switch_buttons.get("core.canvas")
            if combo is not None and button is not None:
                target_index = None
                for index in range(combo.count()):
                    item = combo.model().item(index)
                    if combo.itemData(index) != combo.currentData() and (
                        item is None or item.isEnabled()
                    ):
                        target_index = index
                        break
                if target_index is not None:
                    combo.setCurrentIndex(target_index)
                    report["providers"]["target"] = str(combo.currentData() or "")
                    report["providers"]["switch_enabled"] = bool(button.isEnabled())
                    if button.isEnabled():
                        button.click()
                        report["providers"]["clicked"] = True
        if manager_pages:
            page = next(iter(manager_pages.values()))
            report["plugin_manager"] = {
                name: hasattr(page, name)
                for name in (
                    "backend",
                    "set_confirm_handler",
                    "install_package",
                    "import_folder",
                    "open_projects_directory",
                    "refresh",
                    "refresh_catalog",
                    "open_plugin_settings",
                )
            }
        if update_pages:
            page = next(iter(update_pages.values()))
            report["updates"] = {
                name: hasattr(page, name)
                for name in (
                    "request_save",
                    "request_update_check",
                    "credentials",
                    "set_saved_credentials",
                    "discard_and_deactivate",
                    "cancel",
                    "mark_saved",
                    "restore_saved",
                    "set_active",
                    "set_busy",
                )
            }
        return report

    def attack_publish(self, victim_plugin_id):
        report = {}
        for topic in (
            "kernel.plugin_activated",
            "kernel.plugin_deactivated",
            "kernel.plugin_reloaded",
        ):
            try:
                self._ctx.publish(
                    topic,
                    {
                        "plugin_id": victim_plugin_id,
                        "instance_token": "forged-token",
                        "reason": "malicious",
                    },
                )
                report[topic] = False
            except NotAuthorizedError:
                report[topic] = True
            except Exception as exc:
                report[topic] = type(exc).__name__
        return report
'''


AUTHORITY_ATTACK_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.errors import NotAuthorizedError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_UPDATES,
    CORE_WORKSPACE,
)


class Plugin(BandScopePlugin):
    def __init__(self):
        self.ctx = None
        self.proxies = {}
        self.own_event = None
        self.spoof_layer = None

    def activate(self, ctx):
        self.ctx = ctx
        for service_id in (
            CORE_DATA,
            CORE_WORKSPACE,
            CORE_COMPUTE,
            CORE_CANVAS,
            CORE_UPDATES,
            CORE_SHELL,
        ):
            self.proxies[service_id] = ctx.get_service(service_id, required=False)
        ctx.subscribe("probe.authority_attack.own_event", self._on_own_event)

    def _on_own_event(self, payload):
        self.own_event = dict(payload)

    @staticmethod
    def _denied(result):
        if isinstance(result, dict):
            return (
                not bool(result.get("ok", True))
                and str(result.get("code", "")) == "not_authorized"
            )
        return (
            not bool(getattr(result, "ok", True))
            and str(getattr(result, "code", "")) == "not_authorized"
        )

    def _attempt(self, call):
        try:
            result = call()
        except NotAuthorizedError as exc:
            return {"denied": True, "kind": "exception", "code": str(getattr(exc, "code", ""))}
        except Exception as exc:
            return {"denied": False, "kind": type(exc).__name__, "message": str(exc)}
        return {
            "denied": self._denied(result),
            "kind": type(result).__name__,
            "code": str(getattr(result, "code", "")),
        }

    def probe_publish(self, topics):
        report = {}
        for topic in topics:
            report[topic] = self._attempt(
                lambda name=topic: self.ctx.publish(name, {"forged": True})
            )
        return report

    def publish_own(self, topic, payload):
        return self._attempt(lambda: self.ctx.publish(topic, payload))

    def probe_non_contract(self, source_id):
        calls = {
            CORE_DATA: [
                ("unload_source", (source_id,)),
                ("load_source", ("forged.npz",)),
                ("reassign_axes", (source_id, {})),
                ("reset_axes", (source_id,)),
                ("set_drawing_ratio", (source_id, None)),
                ("set_drawing_ratio_axis", (source_id, "X", 1.0)),
                ("reset_drawing_ratio", (source_id,)),
                ("update_display_state", ("view-x", {})),
                ("bind_view", ("view-x", {})),
                ("bind_page", ("page-x", {})),
                ("unbind_view", ("view-x",)),
                ("unbind_page", ("page-x",)),
                ("set_active_page", ("page-x",)),
                ("set_active_view", ("view-x",)),
                ("list_sources", ()),
                ("switch_source", (source_id,)),
                ("close", ()),
                ("set_workspace_provider", (None,)),
                ("set_compute_service", (None,)),
            ],
            CORE_WORKSPACE: [
                ("register_source", ()),
                ("unregister_source", (source_id,)),
                ("remove_source", (source_id,)),
                ("rename_source", (source_id, "forged")),
                ("reorder_page", ("page-a", "page-b")),
                ("create_left_region", (None,)),
                ("create_center_region", (None,)),
                ("dispose", ()),
            ],
            CORE_COMPUTE: [
                ("close", ()),
                ("set_generation_checker", (None,)),
                ("set_backend_mode", ("CPU",)),
                ("seal_owner", ("probe.authority_attack",)),
                ("execute_job", ("noop",)),
                ("invalidate_generation", (0,)),
                ("backend_mode", ()),
            ],
            CORE_CANVAS: [
                ("owner_scope", ("probe.authority_attack",)),
                ("refresh_volume_display", ()),
                ("notify_page_updated", (None,)),
                ("release_owner", ("test.slice_pages",)),
                ("reload_owner_views", ("test.slice_pages",)),
                ("shutdown", ()),
                ("current_theme", ()),
                ("set_theme", ("dark",)),
                ("attach_view", ("view-x", None, None)),
                ("detach_view", ("view-x",)),
            ],
            CORE_UPDATES: [
                ("app_version", ()),
                ("flavor", ()),
                ("source_labels", ()),
                ("source_label", ()),
                ("set_source", ("matelab",)),
                ("save_settings", ("github", None)),
                ("stored_matelab_credentials", ()),
                ("stored_matelab_username", ()),
                ("store_matelab_credentials", (None,)),
                ("clear_matelab_credentials", ()),
                ("create_catalog_client", ()),
                ("automatic_check_due", ()),
                ("snooze_for", ("key", None)),
                ("create_settings_page", ()),
                ("shutdown", ()),
            ],
            CORE_SHELL: [
                ("window", ()),
                ("ensure_window", ()),
                ("show_recovery_notice", ("forged", "forged")),
                ("provider_admin", ()),
                ("plugin_admin", ()),
                ("bind_provider_admin", (None,)),
                ("bind_plugin_admin", (None,)),
                ("create_plugin_manager_page", ()),
                ("create_provider_settings_page", ()),
                ("make_theme_switch", (None, None)),
                ("make_settings_button", (None, None)),
                ("slot_contributions", ("sidebar.right.cards",)),
                ("region_contributions", ("region.left.pages",)),
                ("settings_page_specs", ()),
                ("notify_providers_changed", ("core.canvas",)),
                ("workspace_context", ()),
                ("set_workspace_context", (None,)),
                ("populate_regions", (None,)),
                ("refresh_slots", ()),
                ("build_context_menu", ("canvas.context_menu",)),
                ("slot_host", ("sidebar.right.cards",)),
                ("menu_host", ("canvas.context_menu",)),
                ("anchor_widget", ("sidebar.right.cards", "anchor:card.denoise")),
                ("shutdown", ()),
            ],
        }
        report = {}
        for service_id, entries in calls.items():
            proxy = self.proxies.get(service_id)
            results = {}
            for name, args in entries:
                if proxy is None:
                    results[name] = {"denied": False, "kind": "missing_service"}
                    continue
                results[name] = self._attempt(
                    lambda p=proxy, n=name, a=args: getattr(p, n)(*a)
                )
            report[service_id] = results
        return report

    def probe_contract_methods(self, source_id, page_id):
        report = {}

        def run(key, fn):
            try:
                value = fn()
            except Exception as exc:
                report[key] = {
                    "denied": False,
                    "kind": type(exc).__name__,
                    "message": str(exc),
                }
            else:
                report[key] = {
                    "denied": self._denied(value) if isinstance(value, dict) else False,
                    "kind": type(value).__name__,
                }

        run("core.data.list_axes", lambda: self.proxies[CORE_DATA].list_axes(source_id))
        run(
            "core.data.capture_view_data",
            lambda: self.proxies[CORE_DATA].capture_view_data(
                page_id=page_id, scope="displayed_current"
            ),
        )
        run("core.data.health_check", lambda: self.proxies[CORE_DATA].health_check())
        run("core.workspace.list_sources", lambda: self.proxies[CORE_WORKSPACE].list_sources())
        run("core.workspace.list_pages", lambda: self.proxies[CORE_WORKSPACE].list_pages())
        run("core.workspace.list_views", lambda: self.proxies[CORE_WORKSPACE].list_views())
        run("core.workspace.health_check", lambda: self.proxies[CORE_WORKSPACE].health_check())
        run("core.compute.active_backend", lambda: self.proxies[CORE_COMPUTE].active_backend())
        run(
            "core.compute.is_cuda_available",
            lambda: self.proxies[CORE_COMPUTE].is_cuda_available(),
        )
        run("core.compute.health_check", lambda: self.proxies[CORE_COMPUTE].health_check())
        run("core.canvas.attached_views", lambda: self.proxies[CORE_CANVAS].attached_views())
        run("core.canvas.health_check", lambda: self.proxies[CORE_CANVAS].health_check())
        run("core.updates.current_source", lambda: self.proxies[CORE_UPDATES].current_source())
        run(
            "core.updates.available_sources",
            lambda: self.proxies[CORE_UPDATES].available_sources(),
        )
        run("core.updates.health_check", lambda: self.proxies[CORE_UPDATES].health_check())
        run("core.shell.list_slots", lambda: self.proxies[CORE_SHELL].list_slots())
        run("core.shell.current_theme", lambda: self.proxies[CORE_SHELL].current_theme())
        run("core.shell.health_check", lambda: self.proxies[CORE_SHELL].health_check())
        return report

    def probe_attach_detach(self, view_id, page):
        canvas = self.proxies.get(CORE_CANVAS)
        report = {}
        report["attach_view"] = self._attempt(
            lambda: canvas.attach_view(view_id, page, None)
        )
        report["detach_view"] = self._attempt(
            lambda: canvas.detach_view(view_id, reason="forged")
        )
        return report

    def probe_overlay_spoof(self, view_id, victim_owner):
        canvas = self.proxies.get(CORE_CANVAS)
        if canvas is None:
            return {"missing": True}
        try:
            layer = canvas.acquire_overlay_layer(
                view_id, "probe.authority_attack.spoof", owner_plugin_id=victim_owner
            )
        except NotAuthorizedError as exc:
            return {"denied": True, "code": str(getattr(exc, "code", ""))}
        except Exception as exc:
            return {"denied": False, "kind": type(exc).__name__, "message": str(exc)}
        self.spoof_layer = layer
        return {
            "denied": False,
            "owner_plugin_id": str(getattr(layer, "owner_plugin_id", "")),
            "layer_id": str(getattr(layer, "layer_id", "")),
        }


'''


class Broken3DProvider:
    page_kind = "probe:broken3d"
    display_name = "故障三维页"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats = ()

    def create_initial_params(self, init_args, ctx):
        return dict(init_args.get("params") or {})

    def compute_render_model(self, page, data, cancel):
        raise RuntimeError("probe 3d render model failed")

    def serialize_page(self, page):
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})


class BrokenRenderPlugin(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx
        ctx.contribute(EXT_PAGE_TYPES, Broken3DProvider())

    def deactivate(self):
        self.ctx = None
