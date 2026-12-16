# -*- coding: utf-8 -*-
"""R3 工作区测试用的合成提供者、画布替身与激活辅助。"""
from __future__ import annotations

import copy
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE
from tests.support.plugin2_harness import HarnessKernel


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


class FakePageController:
    """假画布返回的页视图控制器。"""

    def __init__(self, view_id: str, page: Any, parent_widget: Any = None, widget: Any = None) -> None:
        self.view_id = view_id
        self.page = page
        self.parent_widget = parent_widget
        self._widget = widget
        self.disposed = 0
        self.view_state: Dict[str, Any] = {}

    def widget(self) -> Any:
        return self._widget

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return dict(self.view_state)

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        self.view_state = dict(state)

    def dispose(self) -> None:
        self.disposed += 1


class FakeCanvasService:
    """记录 attach_view / detach_view / set_view_focused 的 ICanvasService 替身。"""

    def __init__(self, *, use_widgets: bool = False) -> None:
        self.use_widgets = bool(use_widgets)
        self.attach_calls: List[Tuple[str, str, str]] = []
        self.detach_calls: List[Tuple[str, str]] = []
        self.focus_calls: List[Tuple[str, bool]] = []
        self.attached: Dict[str, Tuple[Any, FakePageController]] = {}
        self.healthy = True

    def attach_view(self, view_id: str, page: Any, parent_widget: Any):
        widget = None
        if self.use_widgets:
            from PyQt5.QtWidgets import QWidget

            widget = QWidget()
        controller = FakePageController(str(view_id), page, parent_widget, widget)
        self.attached[str(view_id)] = (page, controller)
        self.attach_calls.append((str(view_id), page.page_id, page.page_kind))
        return controller

    def detach_view(self, view_id: str, *, reason: str = "") -> None:
        entry = self.attached.pop(str(view_id), None)
        if entry is not None:
            entry[1].dispose()
        self.detach_calls.append((str(view_id), str(reason)))

    def set_view_focused(self, view_id: str, focused: bool) -> None:
        self.focus_calls.append((str(view_id), bool(focused)))

    def attached_views(self) -> Tuple[str, ...]:
        return tuple(self.attached.keys())

    def health_check(self) -> bool:
        return bool(self.healthy)


class FakeCanvasPlugin(BandScopePlugin):
    def __init__(self, service: FakeCanvasService) -> None:
        self.service = service

    def activate(self, ctx) -> None:
        self.ctx = ctx
        ctx.register_service(CORE_CANVAS, self.service, version="2.0")


class SynthPageTypeProvider:
    """满足 PageTypeProvider 协议的合成页型：状态存于 PageRecord.provenance["params"]。"""

    def __init__(
        self,
        page_kind: str,
        *,
        display_name: str = "测试页面",
        requires_source: bool = True,
        can_duplicate: bool = True,
        surface_kind: str = "custom_widget",
        export_formats: Sequence[str] = (),
        owner_plugin_id: str = "test.pages",
        is_protected: Any = False,
        icon_name: str = "",
        renameable: bool = True,
    ) -> None:
        self.page_kind = page_kind
        self.display_name = display_name
        self.requires_source = requires_source
        self.can_duplicate = can_duplicate
        self.surface_kind = surface_kind
        self.export_formats = tuple(export_formats)
        self.owner_plugin_id = owner_plugin_id
        self.is_protected = is_protected
        self.icon_name = str(icon_name or "")
        self.renameable = bool(renameable)
        self.init_args: Dict[str, Dict[str, Any]] = {}
        self.serialize_calls: List[str] = []
        self.deserialize_calls: List[Tuple[Dict[str, Any], int]] = []
        self.fail_on_init = False

    def create_initial_params(self, init_args: Mapping[str, Any], ctx) -> Dict[str, Any]:
        if self.fail_on_init:
            raise RuntimeError("初始化失败（测试注入）")
        page_id = str(init_args.get("page_id"))
        self.init_args[page_id] = copy.deepcopy(dict(init_args))
        params = copy.deepcopy(dict(init_args.get("params") or {}))
        params.setdefault("marker", f"init:{page_id}")
        return params

    def compute_render_model(self, page, data, cancel):
        return None

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        return FakePageController(str(view_id), page, parent_widget, None)

    def serialize_page(self, page) -> Dict[str, Any]:
        self.serialize_calls.append(page.page_id)
        params = page.provenance.get("params") or {}
        return copy.deepcopy(dict(params))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        data = copy.deepcopy(dict(payload or {}))
        self.deserialize_calls.append((data, int(schema_version)))
        return data

    def export_payload(self, page, format_id, data):
        raise NotImplementedError


class PageTypePlugin(BandScopePlugin):
    def __init__(self, providers: Sequence[SynthPageTypeProvider]) -> None:
        self.providers = list(providers)

    def activate(self, ctx) -> None:
        self.ctx = ctx
        self.disposables = [ctx.contribute("ext.page_types", provider) for provider in self.providers]


def make_workspace(
    providers: Sequence[SynthPageTypeProvider] = (),
    *,
    use_widgets: bool = False,
    with_canvas: bool = True,
    canvas: Optional[FakeCanvasService] = None,
):
    """用测试替身内核激活假画布/页型插件与 builtin.workspace。"""
    kernel = HarnessKernel(data_root=Path(tempfile.gettempdir()) / "bandscope-workspace-test-data")
    install_harness_extension_owners(kernel)
    provider_instance = None
    if providers:
        provider_instance = kernel.activate(PageTypePlugin(providers), plugin_id="test.pages")
    canvas_service = canvas
    canvas_instance = None
    if with_canvas:
        if canvas_service is None:
            canvas_service = FakeCanvasService(use_widgets=use_widgets)
        canvas_instance = kernel.activate(FakeCanvasPlugin(canvas_service), plugin_id="test.canvas")
    from bandscope.builtin.workspace.entry import WorkspacePlugin

    plugin = WorkspacePlugin()
    workspace_instance = kernel.activate(plugin, plugin_id="builtin.workspace")
    service = kernel.service(CORE_WORKSPACE)
    proxy = workspace_instance.context.get_service(CORE_WORKSPACE)
    assert service is not None
    return SimpleNamespace(
        kernel=kernel,
        providers=list(providers),
        provider_instance=provider_instance,
        canvas=canvas_service,
        canvas_instance=canvas_instance,
        plugin=plugin,
        workspace_instance=workspace_instance,
        service=service,
        proxy=proxy,
    )
