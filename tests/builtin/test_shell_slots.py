# -*- coding: utf-8 -*-
"""builtin.shell 槽位、锚点、可见性、命令、主题、提示与区域承载测试（合成数据）。"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QMenu, QPushButton, QToolButton, QWidget

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_SHELL_THEME_CHANGED,
    EXT_PAGE_TYPES,
    EXT_SHELL_REGIONS,
    EXT_UI_SLOTS,
    ViewRecord,
    ViewState,
    PageRecord,
)
from bandscope.contracts.ui import (
    ANCHOR_IDS,
    REGION_IDS,
    SLOT_IDS,
    AnchorSpec,
    RegionContribution,
    SlotContribution,
    VisibilityPredicate,
    WorkspaceContext,
)
from tests.support.plugin2_harness import HarnessKernel

REPO_ROOT = Path(__file__).resolve().parents[2]
SHELL_DIR = REPO_ROOT / "bandscope" / "builtin" / "shell"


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


def make_harness_kernel():
    kernel = HarnessKernel()
    install_harness_extension_owners(kernel)
    return kernel


class _AppMixin:
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        # 主题是共享纯库的全局状态，用例结束恢复浅色，避免影响其他测试。
        import bandscope.ui.theme as theme

        theme.set_theme("light")
        app = QApplication.instance()
        if app is not None:
            from PyQt5.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()


class ShellManifestTests(unittest.TestCase):
    def test_plugin_json_is_protocol_v2_core_provider(self):
        data = json.loads((SHELL_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], 2)
        self.assertEqual(data["id"], "builtin.shell")
        self.assertEqual(data["api_version"], "2.0")
        self.assertEqual(data["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(data["entry_point"], "entry:ShellPlugin")
        services = {item["service_id"]: item for item in data["provides_services"]}
        self.assertIn("core.shell", services)
        self.assertEqual(services["core.shell"]["role"], "core_provider")
        self.assertIn("builtin.shell:plugins", data["contributes"]["settings_pages"])
        self.assertIn("builtin.shell:providers", data["contributes"]["settings_pages"])

    def test_entry_symbol_exists(self):
        from bandscope.builtin.shell import entry
        from bandscope.contracts.plugin import BandScopePlugin

        self.assertTrue(issubclass(entry.ShellPlugin, BandScopePlugin))


class EmptyShellTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def test_empty_plugin_window_renders_with_all_slots_and_anchors(self):
        service = self.shell
        self.assertEqual(tuple(service.list_slots()), tuple(SLOT_IDS))
        # 契约面固定值：10 个原有槽位 + 第 3 阶段新增的 canvas.selection_toolbar。
        self.assertEqual(len(service.list_slots()), 11)
        # 44 个原有锚点 + 悬浮工具栏新增 5 个（preset_3d/reset/axes/flip/focus）+ 次栏 3 个。
        self.assertEqual(len(service.list_anchors()), 52)
        for slot_id in SLOT_IDS:
            self.assertEqual(tuple(service.list_anchors(slot_id)), tuple(ANCHOR_IDS[slot_id]))
        self.assertEqual(tuple(service.list_anchors("unknown.slot")), ())
        self.assertTrue(service.health_check())

        window = service._ensure_window_raw()
        window.show()
        self.app.processEvents()
        self.assertTrue(window.isVisible())
        self.assertEqual(window.windowTitle(), "BandScope")
        for slot_id in (
            "top_toolbar.left",
            "top_toolbar.right",
            "sidebar.right.cards",
            "canvas.floating_toolbar",
            "canvas.bottom_bar",
            "statusbar.left",
            "statusbar.right",
            "settings.categories",
        ):
            self.assertIsNotNone(window.slot_host(slot_id), slot_id)
        for slot_id in ("canvas.context_menu", "page_tree.context_menu"):
            self.assertIsNotNone(window.menu_host(slot_id), slot_id)
        for region_id in REGION_IDS:
            self.assertIsNotNone(window.region_container(region_id), region_id)
            placeholder = window.region_placeholder(region_id)
            self.assertIsNotNone(placeholder)
            self.assertFalse(placeholder.isHidden())
            self.assertIn(region_id, placeholder.text())

        # 外壳自带顶栏主题开关与设置按钮通过 ui.slot 贡献填充标准锚点。
        theme_cell = window.anchor_cell("top_toolbar.right", "anchor:tb.theme")
        settings_cell = window.anchor_cell("top_toolbar.right", "anchor:tb.settings")
        self.assertIsNotNone(theme_cell)
        self.assertIsNotNone(settings_cell)
        self.assertTrue(theme_cell.findChildren(QWidget))
        self.assertTrue(settings_cell.findChildren(QToolButton))

    def test_window_lazy_creation_and_health_without_qt_window(self):
        # 槽位/锚点查询与健康自检不依赖窗口已经创建。
        service = self.shell
        self.assertTrue(service.health_check())
        self.assertIsNone(service.slot_host("sidebar.right.cards"))

    def test_settings_button_opens_settings_and_regions_hosted(self):
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        buttons = window.anchor_cell("top_toolbar.right", "anchor:tb.settings").findChildren(
            QToolButton
        )
        self.assertTrue(buttons)
        buttons[0].click()
        self.app.processEvents()
        dialog = self.shell._settings_dialog
        self.assertIsNotNone(dialog)
        self.assertTrue(dialog.isVisible())
        self.assertIn("builtin.shell:plugins", dialog.available_page_ids())
        self.assertIn("builtin.shell:providers", dialog.available_page_ids())
        dialog.close()
        self.app.processEvents()

    def test_theme_switch_toggles_theme_and_publishes_event(self):
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        self.assertEqual(self.shell.current_theme(), "light")
        self.shell.set_theme("dark")
        self.app.processEvents()
        self.assertEqual(self.shell.current_theme(), "dark")
        events = self.kernel.events(EVENT_SHELL_THEME_CHANGED)
        self.assertEqual(events[-1][1].get("theme"), "dark")
        # 主题开关控件同步
        from bandscope.ui.day_night_switch import DayNightSwitch

        switches = window.findChildren(DayNightSwitch)
        self.assertTrue(switches)
        self.assertEqual(switches[0].theme_name(), "dark")
        # 设置存储记录主题
        store = self.shell_instance.context.settings_store()
        self.assertEqual(store.get("theme"), "dark")
        with self.assertRaises(ValueError):
            self.shell.set_theme("purple")
        self.shell.set_theme("light")
        self.app.processEvents()
        self.assertEqual(self.shell.current_theme(), "light")
        self.assertEqual(self.kernel.events(EVENT_SHELL_THEME_CHANGED)[-1][1]["theme"], "light")

    def test_toast_and_non_modal_recovery_banner(self):
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        clicked = []
        self.shell.show_toast(
            "warning",
            "切片未完成",
            action_label="重试",
            action_callback=lambda: clicked.append("retry"),
        )
        self.app.processEvents()
        labels = [label.text() for label in window.findChildren(QLabel)]
        self.assertIn("切片未完成", labels)
        retry_buttons = [
            button
            for button in window.findChildren(QPushButton)
            if button.text() == "重试"
        ]
        self.assertTrue(retry_buttons)
        retry_buttons[0].click()
        self.app.processEvents()
        self.assertEqual(clicked, ["retry"])

        # 非模态恢复提示条：不是模态对话框，可点击动作并关闭。
        banner_actions = []
        shown = self.shell.show_recovery_notice(
            "已自动回退默认提供者",
            "核心画布提供者在启动时崩溃，已隔离并回退到随附默认版。",
            actions=[("查看诊断", lambda: banner_actions.append("diag"))],
        )
        self.assertTrue(shown)
        self.app.processEvents()
        banner = window.recovery_banner
        self.assertFalse(banner.isHidden())
        self.assertEqual(banner.title_text, "已自动回退默认提供者")
        self.assertIn("已隔离", banner.message_text)
        action_buttons = banner.action_buttons
        self.assertEqual([b.text() for b in action_buttons], ["查看诊断"])
        action_buttons[0].click()
        self.app.processEvents()
        self.assertEqual(banner_actions, ["diag"])
        banner.dismiss_button.click()
        self.app.processEvents()
        self.assertTrue(banner.isHidden())
        # 非模态：没有新增可见的 QDialog，也没有活动模态窗口
        from PyQt5.QtWidgets import QDialog

        visible_before = {
            id(w) for w in QApplication.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()
        }
        self.shell.show_recovery_notice("回退完成", "已切换回随附默认提供者。")
        self.app.processEvents()
        visible_after = {
            id(w) for w in QApplication.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()
        }
        self.assertEqual(visible_after - visible_before, set())
        self.assertIsNone(QApplication.activeModalWidget())

    def test_commands_registry_and_shortcuts(self):
        service = self.shell
        calls = []
        disposable = service.register_command(
            "demo:ping",
            "测试命令",
            lambda value=0: calls.append(value) or value * 2,
            shortcut="Ctrl+Shift+F9",
        )
        receipt = service.execute_command("demo:ping", value=21)
        self.assertTrue(receipt.ok)
        self.assertEqual(receipt.code, "ok")
        self.assertEqual(receipt.result, 42)
        self.assertEqual(calls, [21])

        # 未知命令
        missing = service.execute_command("demo:missing")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, "unknown_command")

        # 重复注册被拒绝
        with self.assertRaises(ValueError):
            service.register_command("demo:ping", "重复", lambda: None)

        # when 条件控制命令可用性与快捷键行为
        guarded_calls = []
        service.register_command(
            "demo:only2d",
            "仅 2D",
            lambda: guarded_calls.append(1),
            when=VisibilityPredicate(view_kinds=("2d",)),
        )
        service.set_workspace_context(WorkspaceContext(view_kind="3d"))
        blocked = service.execute_command("demo:only2d")
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, "command_unavailable")
        service.set_workspace_context(WorkspaceContext(view_kind="2d"))
        allowed = service.execute_command("demo:only2d")
        self.assertTrue(allowed.ok)
        self.assertEqual(guarded_calls, [1])
        service.set_workspace_context(None)

        # 处理器异常转成失败回执，不拖垮外壳
        service.register_command("demo:boom", "抛错", lambda: (_ for _ in ()).throw(RuntimeError("炸")))
        failed = service.execute_command("demo:boom")
        self.assertFalse(failed.ok)
        self.assertEqual(failed.code, "command_failed")
        self.assertIn("炸", failed.message)

        # 快捷键注册到主窗口，释放后移除
        window = service._ensure_window_raw()
        self.assertIn("demo:ping", service._shortcuts)
        shortcut = service._shortcuts["demo:ping"]
        self.assertIs(shortcut.parent(), service._window)
        shortcut.activated.emit()
        self.assertEqual(calls, [21, 0])
        disposable.release()
        self.assertNotIn("demo:ping", service._shortcuts)
        self.assertFalse(service.execute_command("demo:ping").ok)
        # 释放后可以重新注册同名命令
        again = service.register_command("demo:ping", "再次注册", lambda: "ok")
        self.assertEqual(service.execute_command("demo:ping").result, "ok")
        again.release()

    def test_contribute_slot_and_region_direct_disposable(self):
        service = self.shell
        window = service._ensure_window_raw()
        window.show()
        self.app.processEvents()
        from bandscope.kernel.caller import caller_scope

        with caller_scope("builtin.shell", context=self.shell_instance.context):
            disposable = service.contribute_slot(
                SlotContribution(
                    item_id="direct:button",
                    slot_id="sidebar.right.cards",
                    anchor=AnchorSpec("anchor:card.denoise", "after"),
                    order=1.0,
                    widget_factory=lambda parent, ctx: QPushButton("直接注册", parent),
                )
            )
        self.app.processEvents()
        host = window.slot_host("sidebar.right.cards")
        self.assertEqual(
            [w.text() for w in host.widgets_for_item("direct:button")], ["直接注册"]
        )
        disposable.release()
        self.app.processEvents()
        self.assertEqual(host.widgets_for_item("direct:button"), [])
        self.assertEqual(
            [
                b.text()
                for b in host.anchor_cell("anchor:card.denoise").findChildren(QPushButton)
            ],
            [],
        )

        with caller_scope("builtin.shell", context=self.shell_instance.context):
            region_disposable = service.contribute_region(
                RegionContribution(
                    region_id="region.center.views",
                    factory=lambda parent, ctx: QLabel("中心区域", parent),
                    order=1.0,
                )
            )
        window.refresh_all()
        self.app.processEvents()
        center = window.region_container("region.center.views")
        labels = [label.text() for label in center.findChildren(QLabel)]
        self.assertIn("中心区域", labels)
        self.assertTrue(window.region_placeholder("region.center.views").isHidden())
        region_disposable.release()
        window.refresh_all()
        self.app.processEvents()
        labels = [label.text() for label in center.findChildren(QLabel)]
        self.assertNotIn("中心区域", labels)
        self.assertFalse(window.region_placeholder("region.center.views").isHidden())

    def test_shutdown_closes_window_and_marks_unhealthy(self):
        service = self.shell
        window = service._ensure_window_raw()
        window.show()
        self.shell._open_settings_dialog()
        self.app.processEvents()
        self.shell_instance.deactivate()
        self.app.processEvents()
        self.assertFalse(service.health_check())
        self.assertIsNone(service._ensure_window_raw())
        from PyQt5.QtCore import QCoreApplication, QEvent

        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()
        remaining = [
            w
            for w in QApplication.topLevelWidgets()
            if isinstance(w, QWidget)
            and w.objectName() == "BandScopeShellWindow"
            and w.isVisible()
        ]
        self.assertEqual(remaining, [])


def _shell_plugin():
    from bandscope.builtin.shell.entry import ShellPlugin

    return ShellPlugin()


# --------------------------------------------------------------------------- 相对锚点 / 可见性 / 菜单


class _ButtonFactory:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def __call__(self, parent, ctx):
        self.calls.append((parent, ctx))
        button = QPushButton(self.text, parent)
        button.setObjectName(f"probeButton::{self.text}")
        return button


class ProbePlugin(BandScopePlugin):
    """外部测试插件：向去噪卡片锚点挂载多处按钮并贡献菜单动作。"""

    def __init__(self, *, context_predicate=None, on_command=None):
        self.ctx = None
        self.context_predicate = context_predicate
        self.on_command = on_command
        self.released = False

    def activate(self, ctx):
        self.ctx = ctx
        self.predicate = self.context_predicate or VisibilityPredicate(view_kinds=("2d",))
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:after_late",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec("anchor:card.denoise", "after"),
                order=20.0,
                widget_factory=_ButtonFactory("after-late"),
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:after_early",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec("anchor:card.denoise", "after"),
                order=10.0,
                widget_factory=_ButtonFactory("after-early"),
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:before",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec("anchor:card.denoise", "before"),
                order=1.0,
                widget_factory=_ButtonFactory("before"),
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:footer",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec("anchor:card.denoise", "inside_footer"),
                order=1.0,
                widget_factory=_ButtonFactory("inside-footer"),
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:header",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec("anchor:card.denoise", "inside_header"),
                order=1.0,
                widget_factory=_ButtonFactory("inside-header"),
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="anchor:card.denoise",
                slot_id="sidebar.right.cards",
                order=100.0,
                widget_factory=_ButtonFactory("denoise-card"),
            ),
        )
        # 动态可见性按钮（2D 时显示）
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="probe:visibility",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec("anchor:card.denoise", "after"),
                order=5.0,
                when=self.predicate,
                widget_factory=_ButtonFactory("visible-2d-only"),
            ),
        )

    def deactivate(self):
        self.released = True


class AnchorLayoutTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.probe_instance = self.kernel.activate(
            ProbePlugin(), plugin_id="probe.plugin", version="1.0.0"
        )
        self.window = self.shell._ensure_window_raw()
        self.window.show()
        self.app.processEvents()
        self.host = self.window.slot_host("sidebar.right.cards")

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def test_anchor_relative_positions_and_sorting(self):
        host = self.host
        cell = host.anchor_cell("anchor:card.denoise")
        self.assertIsNotNone(cell)
        # 主体、页眉、页脚内容各就各位
        self.assertEqual(
            [b.text() for b in cell.body.findChildren(QPushButton)], ["denoise-card"]
        )
        self.assertEqual(
            [b.text() for b in cell.header.findChildren(QPushButton)], ["inside-header"]
        )
        self.assertEqual(
            [b.text() for b in cell.footer.findChildren(QPushButton)], ["inside-footer"]
        )
        # before 在锚点单元之前；after 按 (order, item_id) 排序：5.0 visible → 10 early → 20 late
        ordered = [item[0] for item in host.ordered_items()]
        self.assertLess(ordered.index("probe:before"), ordered.index("anchor:card.denoise"))
        self.assertLess(ordered.index("anchor:card.denoise"), ordered.index("probe:visibility"))
        self.assertLess(ordered.index("probe:visibility"), ordered.index("probe:after_early"))
        self.assertLess(ordered.index("probe:after_early"), ordered.index("probe:after_late"))
        # 布局内控件顺序：before widget、锚点单元、visibility、early、late（末尾 stretch 之后不参与）
        layout = host.layout()
        widgets = []
        for index in range(layout.count()):
            widget = layout.itemAt(index).widget()
            if widget is not None:
                widgets.append(widget)
        def _find_index(target):
            for index, widget in enumerate(widgets):
                if widget is target or (isinstance(widget, QPushButton) and widget.text() == target):
                    return index
            raise AssertionError(f"未找到控件：{target}")
        self.assertLess(_find_index("before"), _find_index(cell))
        self.assertLess(_find_index(cell), _find_index("visible-2d-only"))
        self.assertLess(_find_index("visible-2d-only"), _find_index("after-early"))
        self.assertLess(_find_index("after-early"), _find_index("after-late"))

    def test_visibility_predicate_dynamic_reflow(self):
        host = self.host
        button = host.widgets_for_item("probe:visibility")[0]
        # 默认上下文 view_kind=""，不满足 ("2d",)
        self.assertTrue(button.isHidden())
        self.assertFalse(host.entry_visible("probe:visibility"))

        self.shell.set_workspace_context(WorkspaceContext(view_kind="2d", has_source=True))
        self.app.processEvents()
        self.assertFalse(button.isHidden())
        self.assertTrue(button.isVisible())
        self.assertTrue(host.entry_visible("probe:visibility"))

        self.shell.set_workspace_context(WorkspaceContext(view_kind="3d", has_source=True))
        self.app.processEvents()
        self.assertTrue(button.isHidden())
        self.assertFalse(button.isVisible())
        self.assertFalse(host.entry_visible("probe:visibility"))

        # 显隐切换后重排布局：隐藏项不占位，但仍在原顺序位置
        self.shell.set_workspace_context(WorkspaceContext(view_kind="2d"))
        self.app.processEvents()
        self.assertFalse(button.isHidden())
        self.shell.set_workspace_context(None)

    def test_deactivation_leaves_zero_residual_widgets(self):
        host = self.host
        self.assertGreater(len(host.findChildren(QPushButton)), 0)
        self.probe_instance.deactivate()
        self.shell.refresh_slots()
        self.app.processEvents()
        self.assertEqual(host.ordered_items(), [])
        cell = host.anchor_cell("anchor:card.denoise")
        self.assertEqual(cell.findChildren(QPushButton), [])
        self.assertTrue(cell.isHidden())
        # 仅剩外壳自身顶栏按钮，侧栏去噪锚点区零残余
        for item_id in (
            "probe:after_late",
            "probe:after_early",
            "probe:before",
            "probe:footer",
            "probe:header",
            "probe:visibility",
            "anchor:card.denoise",
        ):
            self.assertEqual(host.widgets_for_item(item_id), [])

    def test_recontribute_after_refresh_preserves_widget_instance(self):
        host = self.host
        before = host.widgets_for_item("probe:after_early")[0]
        self.shell.refresh_slots()
        self.app.processEvents()
        after = host.widgets_for_item("probe:after_early")[0]
        self.assertIs(before, after)


class _FakeWorkspace:
    def __init__(self):
        self.view = None
        self.pages = {}

    def active_view(self):
        return self.view

    def get_page(self, page_id):
        return self.pages.get(page_id)


class _WorkspaceHostPlugin(BandScopePlugin):
    def __init__(self, workspace, page_type=None):
        self.workspace = workspace
        self.page_type = page_type

    def activate(self, ctx):
        self.ctx = ctx
        ctx.register_service(CORE_WORKSPACE, self.workspace, version="2.0")
        if self.page_type is not None:
            ctx.contribute(EXT_PAGE_TYPES, self.page_type)


class _FakePageType:
    def __init__(self, page_kind, surface_kind):
        self.page_kind = page_kind
        self.display_name = page_kind
        self.requires_source = True
        self.can_duplicate = True
        self.surface_kind = surface_kind


class WorkspaceContextTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.workspace = _FakeWorkspace()
        self.kernel.activate(
            _WorkspaceHostPlugin(self.workspace, _FakePageType("demo:custom", "custom_widget")),
            plugin_id="demo.workspace",
            version="1.0.0",
        )

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def test_context_derived_from_workspace_service(self):
        self.assertEqual(self.shell.workspace_context().view_kind, "")
        self.workspace.view = ViewRecord(
            view_id="v1", slot_index=0, view_state=ViewState.EMPTY
        )
        context = self.shell.workspace_context()
        self.assertEqual(context.view_kind, "empty")
        self.assertFalse(context.has_source)
        self.assertEqual(context.view_id, "v1")

        page = PageRecord(
            page_id="p1",
            source_id="s1",
            parent_page_id=None,
            page_kind="demo:custom",
            owner_plugin_id="demo.workspace",
            title="自定义页",
        )
        self.workspace.pages["p1"] = page
        self.workspace.view = ViewRecord(
            view_id="v2",
            slot_index=1,
            view_state=ViewState.BOUND,
            page_id="p1",
            source_id="s1",
            is_focused=True,
        )
        context = self.shell.workspace_context()
        self.assertEqual(context.view_kind, "custom")
        self.assertEqual(context.page_kind, "demo:custom")
        self.assertTrue(context.has_source)
        self.assertEqual(context.source_id, "s1")
        self.assertEqual(context.page_id, "p1")
        self.assertEqual(context.view_id, "v2")

    def test_workspace_event_refreshes_visibility(self):
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        self.kernel.activate(
            ProbePlugin(context_predicate=VisibilityPredicate(view_kinds=("2d",))),
            plugin_id="probe.plugin",
            version="1.0.0",
        )
        self.shell.refresh_slots()
        host = window.slot_host("sidebar.right.cards")
        button = host.widgets_for_item("probe:visibility")[0]
        self.assertTrue(button.isHidden())

        class _SurfaceType:
            page_kind = "demo:2d"
            display_name = "2D"
            requires_source = True
            can_duplicate = True
            surface_kind = "2d"

        probe_ctx = self.kernel.instances()[-1].context
        probe_ctx.contribute(EXT_PAGE_TYPES, _SurfaceType())
        self.workspace.pages["p2"] = PageRecord(
            page_id="p2",
            source_id="s1",
            parent_page_id=None,
            page_kind="demo:2d",
            owner_plugin_id="demo.workspace",
            title="2D 页",
        )
        self.workspace.view = ViewRecord(
            view_id="v9", slot_index=0, view_state=ViewState.BOUND, page_id="p2", source_id="s1"
        )
        # 工作区事件驱动外壳刷新并依据派生上下文重排显隐
        probe_ctx.publish("workspace.focus_changed", {"view_id": "v9"})
        self.app.processEvents()
        self.assertFalse(button.isHidden())
        self.assertTrue(button.isVisible())


class MenuSlotTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def test_broken_visibility_predicate_does_not_break_sibling_items(self):
        from PyQt5.QtWidgets import QAction, QLabel

        broken_when = VisibilityPredicate(
            predicate=lambda _ctx: (_ for _ in ()).throw(RuntimeError("pred boom"))
        )

        class MixedPlugin(BandScopePlugin):
            def activate(self, ctx):
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="p.bad:card",
                        slot_id="sidebar.right.cards",
                        anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                        order=1.0,
                        when=broken_when,
                        widget_factory=lambda parent, _ctx: QLabel("bad", parent),
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="p.ok:card",
                        slot_id="sidebar.right.cards",
                        anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                        order=2.0,
                        widget_factory=lambda parent, _ctx: QLabel("ok", parent),
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="p.bad:act",
                        slot_id="canvas.context_menu",
                        order=1.0,
                        when=broken_when,
                        action_factory=lambda _ctx: QAction("bad"),
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="p.ok:act",
                        slot_id="canvas.context_menu",
                        order=2.0,
                        action_factory=lambda _ctx: QAction("ok"),
                    ),
                )

        self.kernel.activate(MixedPlugin(), plugin_id="p.mixed", version="1.0.0")
        self.shell.ensure_window()
        window = self.shell._window
        host = window.slot_host("sidebar.right.cards")
        self.assertFalse(host.entry_visible("p.bad:card"))
        self.assertTrue(host.entry_visible("p.ok:card"))
        menu = self.shell.build_context_menu("canvas.context_menu")
        labels = [action.text() for action in menu.actions()]
        self.assertIn("ok", labels)
        self.assertNotIn("bad", labels)

    def test_context_menu_ordering_and_visibility(self):
        from PyQt5.QtWidgets import QAction

        class MenuPlugin(BandScopePlugin):
            def activate(self, ctx):
                def _dos(ctx):
                    action = QAction("能级态密度", None)
                    action.setData("dos")
                    return action

                def _submenu(ctx):
                    menu = QMenu("处理分析")
                    menu.setObjectName("ProbeAnalysisSubmenu")
                    second = menu.addAction("二阶导")
                    second.setData("second_derivative")
                    return menu

                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="menu:after",
                        slot_id="canvas.context_menu",
                        anchor=AnchorSpec("anchor:ctx.analysis_submenu", "after"),
                        order=20.0,
                        action_factory=lambda c: _action("后续项", "after"),
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="anchor:ctx.analysis_submenu",
                        slot_id="canvas.context_menu",
                        order=10.0,
                        action_factory=_submenu,
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="menu:before",
                        slot_id="canvas.context_menu",
                        anchor=AnchorSpec("anchor:ctx.analysis_submenu", "before"),
                        order=5.0,
                        action_factory=lambda c: _action("前置项", "before"),
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="menu:dos",
                        slot_id="canvas.context_menu",
                        anchor=AnchorSpec("anchor:ctx.analysis_submenu", "inside_footer"),
                        order=10.0,
                        when=VisibilityPredicate(has_source=True),
                        action_factory=_dos,
                    ),
                )
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="menu:separator_like",
                        slot_id="page_tree.context_menu",
                        order=1.0,
                        action_factory=lambda c: _action("打开视图", "open"),
                    ),
                )

        def _action(text, data):
            action = QAction(text, None)
            action.setData(data)
            return action

        self.kernel.activate(MenuPlugin(), plugin_id="probe.menu", version="1.0.0")

        # 默认上下文 has_source=False：带可见性条件的「能级态密度」不出现
        menu = self.shell.build_context_menu("canvas.context_menu")
        texts = [a.text() for a in menu.actions()]
        self.assertIn("处理分析", texts)
        self.assertIn("前置项", texts)
        self.assertIn("后续项", texts)
        self.assertNotIn("能级态密度", texts)
        self.assertLess(texts.index("前置项"), texts.index("处理分析"))
        self.assertLess(texts.index("处理分析"), texts.index("后续项"))
        submenu = [a for a in menu.actions() if a.text() == "处理分析"][0].menu()
        self.assertIsNotNone(submenu)
        self.assertEqual([a.text() for a in submenu.actions()], ["二阶导"])

        # 有数据源时 inside_footer 项出现（在锚点之后、after 项之前）
        self.shell.set_workspace_context(WorkspaceContext(has_source=True))
        menu2 = self.shell.build_context_menu("canvas.context_menu")
        texts2 = [a.text() for a in menu2.actions()]
        self.assertIn("能级态密度", texts2)
        self.assertLess(texts2.index("处理分析"), texts2.index("能级态密度"))
        self.assertLess(texts2.index("能级态密度"), texts2.index("后续项"))
        self.shell.set_workspace_context(None)

        # 持久菜单宿主随刷新更新
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        host = window.menu_host("page_tree.context_menu")
        self.assertIsNotNone(host)
        self.assertEqual([a.text() for a in host.menu.actions()], ["打开视图"])
        with self.assertRaises(ValueError):
            self.shell.build_context_menu("not.a.menu.slot")

    def test_action_factory_in_toolbar_creates_button(self):
        from PyQt5.QtWidgets import QAction

        class ToolbarPlugin(BandScopePlugin):
            def activate(self, ctx):
                def _action(ctx):
                    action = QAction("导出", None)
                    action.setData("export")
                    return action

                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="toolbar:export",
                        slot_id="top_toolbar.left",
                        order=1.0,
                        action_factory=_action,
                    ),
                )

        self.kernel.activate(ToolbarPlugin(), plugin_id="probe.toolbar", version="1.0.0")
        window = self.shell._ensure_window_raw()
        window.show()
        self.app.processEvents()
        host = window.slot_host("top_toolbar.left")
        widgets = host.widgets_for_item("toolbar:export")
        self.assertEqual(len(widgets), 1)
        self.assertIsInstance(widgets[0], QToolButton)
        self.assertEqual(widgets[0].text(), "导出")


if __name__ == "__main__":
    unittest.main()
