# -*- coding: utf-8 -*-
"""builtin.shell 的 view_kind 按页面解析（对齐画布 surface_kind_for(page) 逻辑）。

覆盖：
- 提供者可选成员 surface_kind_for(page) 优先于静态 surface_kind（含升级 / 降级 / 抛错回退）；
- 静态 2d 页型按页面参数 source_view / derivative_snapshot.view == "3d" 提升；
- 「返回 3D」兜底路径同样使用按页解析的来源页类型。
"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_PAGE_TYPES,
    PageRecord,
    ViewRecord,
    ViewState,
)
from tests.builtin.test_shell_slots import _shell_plugin, make_harness_kernel


class _Provider:
    def __init__(self, page_kind, surface_kind, hook=None):
        self.page_kind = page_kind
        self.display_name = page_kind
        self.requires_source = True
        self.can_duplicate = True
        self.surface_kind = surface_kind
        if hook is not None:
            self.surface_kind_for = hook


class _FakeWorkspace:
    def __init__(self):
        self.pages = {}
        self.view = None
        self.views = []
        self.return_map = {}

    def active_view(self):
        return self.view

    def list_views(self):
        return tuple(self.views)

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def list_pages(self, source_id=None):
        return tuple(self.pages.values())

    def list_sources(self):
        return ()

    def resolve_return_3d_page(self, page_id):
        return self.return_map.get(str(page_id))


class _EnvPlugin(BandScopePlugin):
    def __init__(self, workspace, providers):
        self.workspace = workspace
        self.providers = tuple(providers)

    def activate(self, ctx):
        self.ctx = ctx
        ctx.register_service(CORE_WORKSPACE, self.workspace, version="2.0")
        for provider in self.providers:
            ctx.contribute(EXT_PAGE_TYPES, provider)


def _page(page_id, page_kind, params=None):
    return PageRecord(
        page_id=page_id,
        source_id="s1",
        parent_page_id=None,
        page_kind=page_kind,
        owner_plugin_id="probe.shell.kind",
        title=page_id,
        provenance={"params": dict(params or {})},
    )


class ShellViewKindResolutionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys

        from PyQt5.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.addCleanup(self.kernel.shutdown)
        self.kernel.activate(_shell_plugin(), plugin_id="builtin.shell", version="2.0.0")
        self.shell = self.kernel.service(CORE_SHELL)
        self.workspace = _FakeWorkspace()

    def _install(self, providers):
        self.kernel.activate(
            _EnvPlugin(self.workspace, providers),
            plugin_id="probe.shell.kind",
            version="1.0.0",
        )

    def _bind(self, page):
        self.workspace.pages[page.page_id] = page
        view = ViewRecord(
            view_id="v-1",
            slot_index=0,
            view_state=ViewState.BOUND,
            page_id=page.page_id,
            source_id=page.source_id,
            is_focused=True,
        )
        self.workspace.view = view
        self.workspace.views = [view]
        return self.shell.workspace_context()

    def test_surface_kind_for_hook_overrides_static_kind_per_page(self):
        provider = _Provider(
            "probe:dynamic",
            "2d",
            hook=lambda page: "3d" if page.page_id == "p-3d" else "2d",
        )
        self._install([provider])
        ctx3d = self._bind(_page("p-3d", "probe:dynamic"))
        self.assertEqual(ctx3d.view_kind, "3d")
        self.assertEqual(ctx3d.page_kind, "probe:dynamic")
        ctx2d = self._bind(_page("p-2d", "probe:dynamic"))
        self.assertEqual(ctx2d.view_kind, "2d")

    def test_hook_can_downgrade_static_3d_and_map_custom_widget(self):
        self._install(
            [
                _Provider("probe:down", "3d", hook=lambda page: "2d"),
                _Provider("probe:widget", "2d", hook=lambda page: "custom_widget"),
            ]
        )
        self.assertEqual(self._bind(_page("p-down", "probe:down")).view_kind, "2d")
        self.assertEqual(self._bind(_page("p-widget", "probe:widget")).view_kind, "custom")

    def test_declared_3d_view_promotes_static_2d_page_without_hook(self):
        self._install([_Provider("probe:plain2d", "2d")])
        for params in (
            {"source_view": "3d"},
            {"derivative_snapshot": {"view": "3d"}},
        ):
            with self.subTest(params=params):
                ctx = self._bind(_page("p-declared", "probe:plain2d", params))
                self.assertEqual(ctx.view_kind, "3d")
        self.assertEqual(
            self._bind(_page("p-plain", "probe:plain2d", {"source_view": "2d"})).view_kind,
            "2d",
        )

    def test_static_3d_provider_is_not_downgraded_by_page_view_param(self):
        self._install([_Provider("probe:locked3d", "3d")])
        ctx = self._bind(
            _page("p-locked", "probe:locked3d", {"source_view": "2d"})
        )
        self.assertEqual(ctx.view_kind, "3d")

    def test_hook_returning_empty_or_raising_falls_back_to_static_and_page_params(self):
        def _raise(_page):
            raise RuntimeError("probe surface_kind_for failure")

        self._install(
            [
                _Provider("probe:none", "2d", hook=lambda page: None),
                _Provider("probe:raise", "2d", hook=_raise),
            ]
        )
        self.assertEqual(
            self._bind(_page("p-none", "probe:none", {"source_view": "3d"})).view_kind,
            "3d",
        )
        with self.assertLogs(level="ERROR"):
            ctx = self._bind(
                _page("p-raise", "probe:raise", {"source_view": "3d"})
            )
        self.assertEqual(ctx.view_kind, "3d")

    def test_return_3d_fallback_uses_page_aware_source_resolution(self):
        provider = _Provider(
            "probe:split",
            "2d",
            hook=lambda page: "3d" if page.page_id == "p-src-3d" else "2d",
        )
        self._install([provider])
        self.workspace.pages["p-src-3d"] = _page("p-src-3d", "probe:split")
        self.workspace.pages["p-src-2d"] = _page("p-src-2d", "probe:split")
        child = _page("p-child", "probe:split", {"source_page_id": "p-src-3d"})
        ctx = self._bind(child)
        self.assertEqual(ctx.return_3d_page_id, "p-src-3d")

        child_2d = _page("p-child-2d", "probe:split", {"source_page_id": "p-src-2d"})
        ctx_2d = self._bind(child_2d)
        self.assertIsNone(ctx_2d.return_3d_page_id)

    def test_resolver_result_is_validated_as_3d_page(self):
        provider = _Provider(
            "probe:split",
            "2d",
            hook=lambda page: "3d" if page.page_id == "p-resolved-3d" else "2d",
        )
        self._install([provider])
        self.workspace.pages["p-resolved-3d"] = _page("p-resolved-3d", "probe:split")
        self.workspace.pages["p-resolved-2d"] = _page("p-resolved-2d", "probe:split")
        child = _page("p-child-resolved", "probe:split")
        self.workspace.pages[child.page_id] = child

        # 解析器返回非 3D 页面或不存在页面时不得透传。
        for bad in ("p-resolved-2d", "p-missing"):
            with self.subTest(resolved=bad):
                self.workspace.return_map = {child.page_id: bad}
                ctx = self._bind(child)
                self.assertIsNone(ctx.return_3d_page_id)

        self.workspace.return_map = {child.page_id: "p-resolved-3d"}
        ctx = self._bind(child)
        self.assertEqual(ctx.return_3d_page_id, "p-resolved-3d")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
