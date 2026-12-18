# -*- coding: utf-8 -*-
"""1.x 形态与功能对齐回归：视图右键菜单上下文过滤与路径切片完整交互链路。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

# 冒烟标志只在模块运行期间设置：导入期设置会泄漏到同进程后续模块，
# 例如 test_updates_controller 会因此把 controller.start() 判为冒烟而失败。
_SMOKE_ENV_KEY = "BANDSCOPE_SMOKE"
_previous_smoke: "str | None" = None


def setUpModule() -> None:
    global _previous_smoke
    _previous_smoke = os.environ.get(_SMOKE_ENV_KEY)
    os.environ[_SMOKE_ENV_KEY] = "1"


def tearDownModule() -> None:
    if _previous_smoke is None:
        os.environ.pop(_SMOKE_ENV_KEY, None)
    else:
        os.environ[_SMOKE_ENV_KEY] = _previous_smoke

from PyQt5.QtCore import Qt

import bandscope.ui.theme as theme
from bandscope.builtin.crop_selection.tools import CROP_TOOL_ID
from bandscope.builtin.slicing.common import PAGE_KIND_PATH_SLICE
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_WORKSPACE
from bandscope.core.path_slice import PathNode
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    page_view,
    process_events,
    show_window,
    synthetic_4d,
    wait_view_snapshot,
)


def _describe_menu(menu):
    items = []
    for action in menu.actions():
        if action.isSeparator():
            items.append("---")
        elif action.menu() is not None:
            sub = [
                a.text() if not a.isSeparator() else "---"
                for a in action.menu().actions()
            ]
            items.append(("SUB", action.text(), sub))
        else:
            items.append(action.text())
    return items


def _all_labels(menu):
    labels = []
    for action in menu.actions():
        if action.isSeparator():
            continue
        if action.text():
            labels.append(action.text())
        if action.menu() is not None:
            labels.extend(_all_labels(action.menu()))
    return labels


class ContextMenuAndPathSliceParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-parity-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def _boot(self):
        runtime, receipt = boot_flow_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        window = show_window(runtime)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        data = runtime.services.lookup(CORE_DATA)
        fixture = synthetic_4d(self.tmp_root / "parity_4d.npz", shape=(12, 12, 10, 4))
        load_source_via_command(runtime, fixture["path"], display_name="合成 4D")
        home = workspace.active_page()
        self.assertIsNotNone(home)
        self.assertIsNotNone(wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)[0])
        process_events(self.app, rounds=3)
        slicing_rt = next(
            inst.plugin.runtime
            for inst in runtime.instances()
            if inst.plugin_id == "builtin.slicing"
        )
        spectral_rt = next(
            inst.plugin.runtime
            for inst in runtime.instances()
            if inst.plugin_id == "builtin.spectral_analysis"
        )
        return window, workspace, canvas, data, home, slicing_rt, spectral_rt

    def test_context_menus_match_legacy_1x_across_views_and_modes(self):
        _window, workspace, canvas, _data, home, slicing_rt, spectral_rt = self._boot()
        home_vid = page_view(workspace, home.page_id).view_id

        forbidden_everywhere = (
            "动量定标…",
            "能量定标…",
            "导出…",
            "载入 Blender 渲染配方…",
            "保存视图配方…",
            "载入视图配方…",
            "显示 3D 坐标轴",
        )

        # 1. 3D 主页：处理分析子菜单 / 局部增强 / 平铺轴标题
        m3d = canvas.open_context_menu(home_vid, execute=False)
        try:
            self.assertEqual(
                _describe_menu(m3d),
                [
                    ("SUB", "处理分析", ["能级态密度", "二阶导"]),
                    "---",
                    "添加局部增强区域",
                    "显示全部增强区域",
                    "---",
                    "轴标题…",
                    "恢复默认文字",
                ],
            )
            labels = _all_labels(m3d)
            for banned in forbidden_everywhere + ("复制色带", "粘贴色带", "使用当前插件重新计算效果"):
                self.assertNotIn(banned, labels)
        finally:
            canvas.close_context_menu()
            m3d.deleteLater()

        # 2. 3D 复现冻结效果页：追加「使用当前插件重新计算效果」
        workspace.update_page_params(home.page_id, {"_restored_effect": {"plugin_id": "demo"}}, recompute=False)
        m3d_restored = canvas.open_context_menu(home_vid, execute=False)
        try:
            self.assertIn("使用当前插件重新计算效果", _all_labels(m3d_restored))
        finally:
            canvas.close_context_menu()
            m3d_restored.deleteLater()
        workspace.update_page_params(home.page_id, {"_restored_effect": None}, recompute=False)

        # 3. 2D XZ 切片（含能量轴）普通态与裁剪态
        slicing_rt.create_axis_slice((1,), source_page=home)
        process_events(self.app, rounds=5)
        xz_page = workspace.active_page()
        wait_view_snapshot(canvas, xz_page.page_id, timeout=15.0, app=self.app)
        xz_vid = page_view(workspace, xz_page.page_id).view_id

        m_xz = canvas.open_context_menu(xz_vid, execute=False)
        try:
            self.assertEqual(
                _describe_menu(m_xz),
                [
                    ("SUB", "处理分析", ["能级态密度", "二阶导"]),
                    "---",
                    "添加局部增强区域",
                    "显示全部增强区域",
                    "---",
                    "横轴标题…",
                    "纵轴标题…",
                    "恢复默认文字",
                    "恢复默认位置",
                ],
            )
        finally:
            canvas.close_context_menu()
            m_xz.deleteLater()

        canvas.activate_tool(xz_vid, CROP_TOOL_ID)
        process_events(self.app, rounds=3)
        m_crop = canvas.open_context_menu(xz_vid, execute=False)
        try:
            self.assertEqual(
                _describe_menu(m_crop),
                [
                    ("SUB", "处理分析", ["能级态密度", "二阶导"]),
                    "---",
                    "横轴标题…",
                    "纵轴标题…",
                    "恢复默认文字",
                    "恢复默认位置",
                    "---",
                    "添加局部增强区域",
                    "显示全部增强区域",
                ],
            )
        finally:
            canvas.close_context_menu()
            m_crop.deleteLater()
        canvas.deactivate_tool(xz_vid, reason="done")

        # 4. 1D 曲线页：仅曲线操作（无处理分析/增强/轴标题）
        dos_receipt = spectral_rt.create_energy_dos(home.page_id, open_view=True, activate=True)
        self.assertTrue(dos_receipt.ok, dos_receipt.message)
        wait_view_snapshot(canvas, dos_receipt.page_id, timeout=15.0, app=self.app)
        dos_vid = page_view(workspace, dos_receipt.page_id).view_id
        m_1d = canvas.open_context_menu(dos_vid, execute=False)
        try:
            labels_1d = _all_labels(m_1d)
            self.assertIn("复制", labels_1d)
            self.assertIn("取对数 (log10)", labels_1d)
            for banned in forbidden_everywhere + ("处理分析", "添加局部增强区域", "横轴标题…", "轴标题…"):
                self.assertNotIn(banned, labels_1d)
        finally:
            canvas.close_context_menu()
            m_1d.deleteLater()

    def test_path_slice_toggle_cursor_colors_menu_layout_and_no_thumbnail(self):
        window, workspace, canvas, data, home, slicing_rt, _spectral_rt = self._boot()

        slicing_rt.create_axis_slice((2,), source_page=home)
        process_events(self.app, rounds=5)
        xy_page = workspace.active_page()
        wait_view_snapshot(canvas, xy_page.page_id, timeout=15.0, app=self.app)
        xy_vid = page_view(workspace, xy_page.page_id).view_id
        xy_surface = canvas._attached(xy_vid).surface

        # 1. 开启路径选点（置黑）：十字光标 + 仅路径选点右键菜单
        self.assertTrue(slicing_rt.toggle_path_tool())
        process_events(self.app, rounds=3)
        self.assertTrue(slicing_rt.path_tool_active(xy_vid))
        self.assertEqual(xy_surface.canvas.cursor().shape(), Qt.CrossCursor)

        m_empty = canvas.open_context_menu(xy_vid, execute=False)
        try:
            self.assertEqual(
                _describe_menu(m_empty),
                ["生成路径切片", "撤销上一点", "清除所有选点", "---", "退出选点"],
            )
            by_text = {a.text(): a for a in m_empty.actions() if a.text()}
            self.assertFalse(by_text["生成路径切片"].isEnabled())
            self.assertFalse(by_text["撤销上一点"].isEnabled())
            self.assertFalse(by_text["清除所有选点"].isEnabled())
            self.assertTrue(by_text["退出选点"].isEnabled())
        finally:
            canvas.close_context_menu()
            m_empty.deleteLater()

        # 2. 落点后：使用主题黑色 accent 与背景色填充（非橘色），右键项启用
        xy_page = slicing_rt.write_path_draft(
            xy_page, [PathNode(1, 2, "P1"), PathNode(6, 8, "P2"), PathNode(10, 4, "P3")]
        )
        slicing_rt.show_preview(xy_vid, xy_page)
        items = slicing_rt.preview_items(xy_vid)
        self.assertTrue(items)
        for item in items:
            kind = type(item).__name__
            if kind in ("Polyline2D", "Text2D"):
                self.assertEqual(item.style.color, theme.ACCENT)
                self.assertNotEqual(item.style.color.lower(), "#ff8a00")
            elif kind == "Handle2D":
                self.assertEqual(item.style.color, theme.BG_2)
                self.assertEqual(item.style.outline_color, theme.ACCENT)

        m_ready = canvas.open_context_menu(xy_vid, execute=False)
        try:
            by_text = {a.text(): a for a in m_ready.actions() if a.text()}
            self.assertTrue(by_text["生成路径切片"].isEnabled())
            self.assertTrue(by_text["撤销上一点"].isEnabled())
            self.assertTrue(by_text["清除所有选点"].isEnabled())
        finally:
            canvas.close_context_menu()
            m_ready.deleteLater()

        # 3. 再点一次（置白）：恢复光标并隐藏草稿选点，再次开启可恢复显示
        self.assertFalse(slicing_rt.toggle_path_tool())
        process_events(self.app, rounds=3)
        self.assertFalse(slicing_rt.path_tool_active(xy_vid))
        self.assertNotEqual(xy_surface.canvas.cursor().shape(), Qt.CrossCursor)
        self.assertEqual(tuple(slicing_rt.preview_items(xy_vid)), ())

        self.assertTrue(slicing_rt.toggle_path_tool())
        process_events(self.app, rounds=3)
        self.assertTrue(slicing_rt.preview_items(xy_vid))

        # 4. 生成路径切片：无 3D 缩略图、右键仅显示竖虚线/点名、路径选择栏位于底部滑条上方
        receipt = slicing_rt.generate_path_slice()
        self.assertIsNotNone(receipt)
        self.assertTrue(receipt.ok, receipt.message)
        process_events(self.app, rounds=5)
        path_page = workspace.active_page()
        self.assertEqual(path_page.page_kind, PAGE_KIND_PATH_SLICE)
        snapshot, _surf, path_vid = wait_view_snapshot(
            canvas, path_page.page_id, timeout=15.0, app=self.app
        )
        self.assertIsNotNone(snapshot)
        self.assertTrue(snapshot.metadata.get("hide_x_ticks"))
        self.assertEqual(
            [label for _pos, label in (snapshot.metadata.get("x_axis_labels") or ())],
            ["P1", "P2", "P3"],
        )
        self.assertIsNone(slicing_rt.path_provider.slice_locator_scene(path_page, data))
        self.assertFalse(slicing_rt.path_tool_active(xy_vid))

        m_path = canvas.open_context_menu(path_vid, execute=False)
        try:
            self.assertEqual(_describe_menu(m_path), ["显示竖虚线", "显示点名"])
        finally:
            canvas.close_context_menu()
            m_path.deleteLater()

        # 路径切片选择栏位于底部滑条上方（全宽纵向堆叠，非右侧并列）
        process_events(self.app, rounds=5)
        bottom_host = window.slot_host("canvas.bottom_bar")
        strip = slicing_rt._strip
        slider_row = getattr(bottom_host, "_bottom_slider_row", None)
        self.assertIsNotNone(strip)
        self.assertIsNotNone(slider_row)
        self.assertTrue(strip.isVisible())
        self.assertTrue(slider_row.isVisible())
        self.assertLessEqual(strip.y() + strip.height(), slider_row.y() + 2)
        self.assertGreaterEqual(strip.width(), slider_row.width() - 4)


if __name__ == "__main__":
    unittest.main()
