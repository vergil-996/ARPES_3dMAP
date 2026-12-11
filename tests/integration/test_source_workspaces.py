# -*- coding: utf-8 -*-
"""多数据源工作区：新增不覆盖、切源恢复、源级关闭、别名与缓存预算。"""
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtTest import QSignalSpy
from PyQt5.QtWidgets import QApplication, QDialog

from bandscope.core.axis_interval import (
    AUTO_DOCKING,
    CONTINUOUS_DOCKING,
    DISCRETE_DOCKING,
    PAN_FRAMES,
    PAN_PHYSICAL,
)
from bandscope.core.source_session import ENTRY_VIEW_RECIPE
from bandscope.exporting.publication_export import capture_snapshot
from bandscope.core.view_recipe import ViewRecipeDocument
from bandscope.processing.compute_backends import recommended_host_cache_budget
from bandscope.ui.axis_assignment_dialog import AxisAssignmentDialog
from bandscope.ui.result_workspace import AnalysisPageSpec
from tests.support.view_recipe import control_window, synthetic_npz


class _WorkspaceFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.first_path = root / "first.npz"
        self.second_path = root / "second.npz"
        synthetic_npz(self.first_path, seed=1)
        synthetic_npz(self.second_path, seed=2)
        self.window = control_window()
        # 清理顺序（LIFO）：关窗 → 等后台摘要线程读完临时文件 → 删目录。
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._settle_background_readers)
        self.addCleanup(self.window.close)

    def _settle_background_readers(self):
        """加载会在后台线程读取 NPZ 计算摘要；临删除目录前等它结束。

        Windows 上文件仍被打开时 ``unlink`` 会报 WinError 32，这里只负责测试的
        临时数据生命周期，不隐藏任何产品断言。
        """
        deadline = time.monotonic() + 2.0
        pending = []
        for session in list(self.window.source_manager):
            core = (session.state or {}).get("core")
            identity = getattr(core, "source_identity", None)
            if identity is not None:
                pending.append(identity.future)
        identity = getattr(self.window.core, "source_identity", None)
        if identity is not None:
            pending.append(identity.future)
        for future in pending:
            try:
                future.result(timeout=max(0.0, deadline - time.monotonic()))
            except Exception:
                pass
        time.sleep(0.05)

    def load_first(self):
        self.assertTrue(self.window.load_data(str(self.first_path)))
        return self.window.source_manager.active_id

    # ------------------------------------------------------------------
    def test_a_second_load_adds_a_workspace_instead_of_replacing(self):
        first_id = self.load_first()
        first_home = self.window.left_workspace.home_page_id
        first_data = self.window.original_raw_data
        self.window.left_workspace.add_page(
            AnalysisPageSpec(
                page_id=self.window._make_page_id(),
                title="第一份的分析",
                page_kind="time_integral",
                source_module="test",
                source_page_id=first_home,
                params={"t_low": 0, "t_up": 1},
            )
        )
        first_pages = set(self.window.left_workspace.page_specs)
        first_current = self.window.left_workspace.current_page_id

        self.assertTrue(self.window.load_data(str(self.second_path)))

        manager = self.window.source_manager
        self.assertEqual(len(manager), 2)
        self.assertEqual(manager.session_ids()[0], first_id)
        self.assertNotEqual(manager.active_id, first_id)
        self.assertEqual(
            [alias for _sid, alias in manager.source_items()],
            ["first", "second"],
        )
        self.assertIsNot(self.window.original_raw_data, first_data)
        # 第一份工作区原样保留，只是暂时不显示。
        first_session = manager.get(first_id)
        self.assertEqual(set(first_session.page_ids), first_pages)
        self.assertEqual(
            set(page.page_id for page in first_session.state["workspace"]["pages"]),
            first_pages,
        )

        switched = self.window.activate_source(first_id)
        self.assertTrue(switched)
        self.assertEqual(set(self.window.left_workspace.page_specs), first_pages)
        self.assertEqual(self.window.left_workspace.current_page_id, first_current)

    def test_reloading_the_same_file_creates_another_independent_workspace(self):
        self.load_first()
        first_home = self.window.left_workspace.home_page_id
        first_data = self.window.original_raw_data
        first_scopes = self.window.data_scopes

        self.assertTrue(self.window.load_data(str(self.first_path)))

        manager = self.window.source_manager
        self.assertEqual(len(manager), 2)
        self.assertNotEqual(self.window.left_workspace.home_page_id, first_home)
        self.assertIsNot(self.window.original_raw_data, first_data)
        self.assertFalse(np.shares_memory(self.window.original_raw_data, first_data))
        self.assertIsNot(self.window.data_scopes, first_scopes)
        self.assertEqual(
            [alias for _sid, alias in manager.source_items()],
            ["first", "first_2"],
        )

    def test_home_titles_follow_source_names_in_every_workspace(self):
        first_id = self.load_first()
        workspace = self.window.left_workspace
        self.assertEqual(workspace.home_spec().title, "first")
        self.assertEqual(workspace.page_tree.entry_titles(), ["first"])

        self.window.load_data(str(self.second_path))
        second_id = self.window.source_manager.active_id
        self.assertEqual(workspace.home_spec().title, "second")

        self.window._commit_source_alias(second_id, "第二份数据")
        self.assertEqual(workspace.home_spec().title, "第二份数据")
        self.assertEqual(workspace.page_tree.entry_titles(), ["第二份数据"])

        self.window.activate_source(first_id)
        self.window._commit_source_alias(second_id, "后台数据")
        second_session = self.window.source_manager.get(second_id)
        second_home = self.window._session_page_by_id(
            second_session, second_session.home_page_id
        )
        self.assertEqual(second_home.title, "后台数据")
        self.assertEqual(workspace.home_spec().title, "first")

        self.window.activate_source(second_id)
        self.assertEqual(workspace.home_spec().title, "后台数据")
        self.window.load_data(str(self.first_path))
        self.assertEqual(self.window.source_manager.active().alias, "first_2")
        self.assertEqual(workspace.home_spec().title, "first_2")
        self.assertEqual(workspace.page_tree.entry_titles(), ["first_2"])

    def test_switching_restores_pages_controls_camera_and_plugin_defaults(self):
        first_id = self.load_first()
        self.window.left_workspace.add_page(
            AnalysisPageSpec(
                page_id=self.window._make_page_id(),
                title="第一份的结果",
                page_kind="time_integral",
                source_module="test",
                source_page_id=self.window.left_workspace.home_page_id,
                params={"t_low": 0, "t_up": 2},
            )
        )
        result_page = self.window.left_workspace.current_page_id
        self.window.timeline_bar.slider_time.setValue(1)
        first_camera = self.window._current_3d_camera_position()

        self.window.load_data(str(self.second_path))
        second_id = self.window.source_manager.active_id
        self.window.timeline_bar.slider_time.setValue(2)

        before_switch = self.window._source_activation_count
        self.assertTrue(self.window.activate_source(first_id))
        # 一次切源只绑定 / 刷新一次；选中当前源不重复激活。
        self.assertEqual(self.window._source_activation_count, before_switch + 1)
        self.assertFalse(self.window.activate_source(first_id))
        self.assertEqual(self.window._source_activation_count, before_switch + 1)
        self.assertEqual(self.window.left_workspace.current_page_id, result_page)
        self.assertEqual(self.window.timeline_bar.slider_time.value(), 1)
        np.testing.assert_allclose(
            np.asarray(self.window._current_3d_camera_position(), dtype=float),
            np.asarray(first_camera, dtype=float),
        )

        self.assertTrue(self.window.activate_source(second_id))
        self.assertEqual(self.window.timeline_bar.slider_time.value(), 2)

    def test_fourth_axis_settings_are_per_source_and_do_not_move_the_selection(self):
        window = self.window
        first_id = self.load_first()
        interval = window.time_interval
        interval.set_locked(False)
        interval.set_low(-0.5)
        interval.set_up(1.0)
        before = interval.as_dict()

        def reject_with_changes(dialog):
            dialog.pan_combo.setCurrentIndex(dialog.pan_combo.findData(PAN_FRAMES))
            dialog.docking_combo.setCurrentIndex(
                dialog.docking_combo.findData(CONTINUOUS_DOCKING)
            )
            return QDialog.Rejected

        with patch.object(AxisAssignmentDialog, "exec_", reject_with_changes):
            self.assertFalse(window.on_source_assignment_requested())
        self.assertEqual(window.source_manager.active().fourth_axis_drag.docking, AUTO_DOCKING)
        self.assertEqual(window.time_interval.as_dict(), before)

        def accept_with_changes(dialog):
            dialog.pan_combo.setCurrentIndex(dialog.pan_combo.findData(PAN_FRAMES))
            dialog.docking_combo.setCurrentIndex(
                dialog.docking_combo.findData(CONTINUOUS_DOCKING)
            )
            return QDialog.Accepted

        with patch.object(AxisAssignmentDialog, "exec_", accept_with_changes), patch.object(
            window, "apply_axis_assignment"
        ) as apply_assignment:
            self.assertTrue(window.on_source_assignment_requested())
        apply_assignment.assert_not_called()
        self.assertEqual(window.time_interval.as_dict(), before)
        self.assertEqual(window.source_manager.active().fourth_axis_drag.docking, CONTINUOUS_DOCKING)
        self.assertEqual(window.source_manager.active().fourth_axis_drag.continuous_pan, PAN_FRAMES)
        first_home = window.left_workspace.home_page_id
        window.left_workspace.add_page(
            AnalysisPageSpec(
                page_id=window._make_page_id(),
                title="同源另一页",
                page_kind="energy_dos",
                source_module="test",
                source_page_id=first_home,
                params={},
            )
        )
        self.assertIs(
            window.time_interval_controller._fourth_axis_drag,
            window.source_manager.active().fourth_axis_drag,
        )
        window.left_workspace.activate_page(first_home)
        self.assertEqual(window.time_interval.as_dict(), before)

        self.assertTrue(window.load_data(str(self.second_path)))
        second_id = window.source_manager.active_id
        self.assertEqual(window.source_manager.active().fourth_axis_drag.docking, AUTO_DOCKING)
        self.assertEqual(
            window.source_manager.active().fourth_axis_drag.continuous_pan,
            PAN_PHYSICAL,
        )
        window.on_fourth_axis_settings_changed(DISCRETE_DOCKING, PAN_PHYSICAL)

        self.assertTrue(window.activate_source(first_id))
        self.assertEqual(window.source_manager.active().fourth_axis_drag.docking, CONTINUOUS_DOCKING)
        self.assertEqual(window.source_manager.active().fourth_axis_drag.continuous_pan, PAN_FRAMES)
        self.assertEqual(window.time_interval.as_dict(), before)
        window.on_fourth_axis_settings_changed(AUTO_DOCKING, PAN_PHYSICAL)

        self.assertTrue(window.activate_source(second_id))
        self.assertEqual(window.source_manager.active().fourth_axis_drag.docking, DISCRETE_DOCKING)
        self.assertTrue(window.activate_source(first_id))
        self.assertEqual(window.source_manager.active().fourth_axis_drag.docking, AUTO_DOCKING)

    def test_switching_sources_commits_old_rotation_and_restores_overlay_state(self):
        window = self.window
        first_id = self.load_first()
        overlay = window.canvas_tool_overlay
        overlay.switch_axes.click()
        overlay.switch_flip.click()
        overlay.show_rotation_panel()
        overlay.edit_rotation.lineEdit().setText("-7.5")
        self.assertTrue(overlay.rotation_panel.isVisible())

        self.assertTrue(window.load_data(str(self.second_path)))
        second_id = window.source_manager.active_id
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertEqual(window.timeline_bar.get_rotation_angle(), 0.0)
        self.assertFalse(overlay.switch_axes.isChecked())
        self.assertFalse(overlay.switch_flip.isChecked())

        overlay.show_rotation_panel()
        overlay.edit_rotation.lineEdit().setText("12.25")
        self.assertTrue(window.activate_source(first_id))
        self.assertFalse(overlay.rotation_panel.isVisible())
        self.assertEqual(window.timeline_bar.get_rotation_angle(), -7.5)
        self.assertEqual(overlay.rotation_panel.dial.angle(), -7.5)
        self.assertIn("−7.5°", overlay.rotation_button.toolTip())
        self.assertFalse(overlay.rotation_button.isChecked())
        self.assertTrue(overlay.switch_axes.isChecked())
        self.assertTrue(overlay.switch_flip.isChecked())

        overlay.show_rotation_panel()
        self.assertEqual(overlay.edit_rotation.text(), "-7.5")
        self.assertTrue(window.activate_source(second_id))
        self.assertEqual(window.timeline_bar.get_rotation_angle(), 12.25)
        self.assertEqual(overlay.rotation_panel.dial.angle(), 12.25)
        self.assertFalse(overlay.switch_axes.isChecked())
        self.assertFalse(overlay.switch_flip.isChecked())

    def test_levels_are_isolated_by_source_and_page_with_synchronized_labels(self):
        first_id = self.load_first()
        window = self.window
        workspace = window.left_workspace
        home_id = workspace.home_page_id
        sliders = (window.page_render.s_low, window.page_render.s_gamma, window.page_render.s_up)

        def set_levels(levels):
            for slider, value in zip(sliders, levels):
                slider.setValue(value)
            window.page_render.s_cmap_low.setValue(levels[0] * 10)
            window.page_render.s_cmap_high.setValue(levels[2] * 10)

        def assert_levels(expected):
            self.assertEqual(window._get_display_levels(), tuple(float(value) for value in expected))
            self.assertEqual([slider.value() for slider in sliders], list(expected))
            self.assertEqual(
                window.page_render.get_display_style()["colormap_range"],
                (expected[0] / 100.0, expected[2] / 100.0),
            )
            self.assertEqual(
                [slider._value_label.text() for slider in sliders],
                [str(value) for value in expected],
            )

        set_levels((11, 61, 81))
        first_result = window._build_axis_integral_spec()
        workspace.add_page(first_result)
        set_levels((21, 71, 91))

        second_result = window._build_axis_integral_spec()
        workspace.add_page(second_result)
        set_levels((31, 66, 86))
        assert_levels((31, 66, 86))

        self.assertTrue(window.load_data(str(self.second_path)))
        second_id = window.source_manager.active_id
        assert_levels((0, 50, 100))
        set_levels((12, 52, 82))

        window.activate_source(first_id)
        self.assertEqual(workspace.current_page_id, second_result.page_id)
        assert_levels((31, 66, 86))
        workspace.activate_page(first_result.page_id)
        assert_levels((21, 71, 91))
        workspace.activate_page(home_id)
        assert_levels((11, 61, 81))

        window.activate_source(second_id)
        assert_levels((12, 52, 82))
        window.activate_source(first_id)
        assert_levels((11, 61, 81))

    def test_group_copy_is_global_and_activation_restores_its_owner_source(self):
        first_id = self.load_first()
        workspace = self.window.left_workspace
        original = workspace.current_spec()
        group = workspace.create_group("常用页面")

        copied = workspace.copy_page_to_group(original.page_id, group.group_id)

        self.assertEqual(workspace.current_page_id, copied.page_id)
        self.assertEqual(self.window.active_page_spec.page_id, copied.page_id)
        self.assertIn(original.page_id, workspace.page_tree._items)
        self.assertNotIn(copied.page_id, workspace.page_tree._items)
        self.assertEqual(workspace.page_tree.group_page_ids(group.group_id), [copied.page_id])

        self.window.load_data(str(self.second_path))
        second_id = self.window.source_manager.active_id

        self.assertNotEqual(second_id, first_id)
        self.assertNotEqual(workspace.current_page_id, copied.page_id)
        self.assertIs(workspace.page_by_id(copied.page_id), copied)
        self.assertNotIn(original.page_id, workspace.page_specs)
        self.assertEqual([item.title for item in workspace.groups], ["常用页面"])
        self.assertEqual(workspace.page_tree.group_page_ids(group.group_id), [copied.page_id])

        workspace._on_tree_page_activated(copied.page_id)

        self.assertEqual(self.window.source_manager.active_id, first_id)
        self.assertEqual(workspace.current_page_id, copied.page_id)
        self.assertEqual(self.window.active_page_spec.page_id, copied.page_id)
        self.assertEqual(self.window.source_manager.owner_of(copied.page_id), first_id)
        self.assertIn(original.page_id, workspace.page_specs)

    def test_closing_a_source_removes_only_its_own_group_copies(self):
        first_id = self.load_first()
        workspace = self.window.left_workspace
        group = workspace.create_group("全局分组")
        first_copy = workspace.copy_page_to_group(workspace.home_page_id, group.group_id)
        self.window.load_data(str(self.second_path))
        second_copy = workspace.copy_page_to_group(workspace.home_page_id, group.group_id)

        self.assertTrue(self.window.close_source(first_id))

        self.assertNotIn(first_copy.page_id, workspace.page_specs)
        self.assertIn(second_copy.page_id, workspace.page_specs)
        self.assertEqual(workspace.page_tree.group_page_ids(group.group_id), [second_copy.page_id])
        self.assertEqual([item.title for item in workspace.groups], ["全局分组"])

    def test_denoise_nodes_and_applied_pipeline_survive_source_roundtrips(self):
        from bandscope.processing.denoise_engines import DenoiseEngines

        window = self.window
        first_nodes = [
            {
                "id": "first-gaussian-light",
                "label": DenoiseEngines.GAUSSIAN_METHOD_NAME,
                "params": {"sigma_kx": 0.75, "sigma_ky": 1.25, "sigma_e": 0.5},
                "enabled": True,
            },
            {
                "id": "first-gaussian-strong",
                "label": DenoiseEngines.GAUSSIAN_METHOD_NAME,
                "params": {"sigma_kx": 2.0, "sigma_ky": 0.25, "sigma_e": 0.75},
                "enabled": True,
            },
            {
                "id": "first-sg",
                "label": DenoiseEngines.SG_METHOD_NAME,
                "params": {"window_length": 5, "polyorder": 2, "smoothing_axis": "kx"},
                "enabled": True,
            },
            {
                "id": "first-wavelet-off",
                "label": DenoiseEngines.WAVELET_METHOD_NAME,
                "params": {
                    "wavelet": "sym4",
                    "level": 1,
                    "threshold_rule": "bayes",
                    "threshold_mode": "hard",
                    "strength": 0.8,
                    "noise_sigma": 0.15,
                },
                "enabled": False,
            },
        ]
        second_nodes = [
            {
                "id": "second-gaussian",
                "label": DenoiseEngines.GAUSSIAN_METHOD_NAME,
                "params": {"sigma_kx": 1.5, "sigma_ky": 0.5, "sigma_e": 1.0},
                "enabled": True,
            },
            {
                "id": "second-median",
                "label": DenoiseEngines.MEDIAN_METHOD_NAME,
                "params": {"size_kx": 1, "size_ky": 3, "size_e": 5},
                "enabled": True,
            },
            {
                "id": "second-low-rank",
                "label": DenoiseEngines.LOW_RANK_METHOD_NAME,
                "params": {"rank": 4},
                "enabled": True,
            },
            {
                "id": "second-nlmeans-off",
                "label": DenoiseEngines.NLM_METHOD_NAME,
                "params": {
                    "patch_size": 5,
                    "patch_distance": 7,
                    "h_scale": 0.9,
                    "noise_sigma": 0.1,
                },
                "enabled": False,
            },
        ]

        def configure_and_apply(nodes):
            pipeline = window.page_render.denoise_pipeline
            pipeline.restore_state({"nodes": nodes})
            self.assertEqual(pipeline.export_state(), {"nodes": nodes})
            settings = window.page_render.get_denoise_settings()
            self.assertEqual(
                [method["id"] for method in settings],
                [node["id"] for node in nodes if node["enabled"]],
            )
            methods = window._normalize_denoise_methods(settings)
            processed = DenoiseEngines.apply_pipeline(
                window.original_raw_data,
                methods,
                max_workers=1,
            )
            window._commit_shared_denoise(methods, processed)
            return window._capture_global_denoise_control_state(), methods, processed

        def assert_source_state(expected):
            controls, methods, processed = expected
            self.assertEqual(window._capture_global_denoise_control_state(), controls)
            self.assertEqual(window.global_denoise_methods, methods)
            np.testing.assert_array_equal(window.shared_denoised_raw_data, processed)

        first_id = self.load_first()
        first_expected = configure_and_apply(first_nodes)
        self.assertEqual(
            [node["label"] for node in first_nodes[:2]],
            [DenoiseEngines.GAUSSIAN_METHOD_NAME] * 2,
        )
        self.assertNotEqual(first_nodes[0]["id"], first_nodes[1]["id"])
        self.assertNotEqual(first_nodes[0]["params"], first_nodes[1]["params"])
        self.assertNotIn(
            "first-wavelet-off",
            [method["id"] for method in first_expected[1]],
        )

        restore_commits = QSignalSpy(window.page_render.denoise_committed)
        with patch.object(
            DenoiseEngines, "apply_pipeline", wraps=DenoiseEngines.apply_pipeline
        ) as restore_apply:
            self.assertTrue(window.load_data(str(self.second_path)))
        restore_apply.assert_not_called()
        self.assertEqual(len(restore_commits), 0)

        second_id = window.source_manager.active_id
        saved_first = window.source_manager.get(first_id).state["denoise_controls"]
        self.assertEqual(saved_first, first_expected[0])
        self.assertNotIn("second_derivative", saved_first)
        self.assertFalse(saved_first["nodes"][-1]["enabled"])
        self.assertNotIn(
            "first-wavelet-off",
            [method["id"] for method in saved_first["methods"]],
        )
        second_expected = configure_and_apply(second_nodes)
        self.assertNotEqual(first_nodes[0]["id"], second_nodes[0]["id"])
        self.assertNotEqual(first_nodes[0]["params"], second_nodes[0]["params"])

        with patch.object(
            DenoiseEngines, "apply_pipeline", wraps=DenoiseEngines.apply_pipeline
        ) as restore_apply:
            self.assertTrue(window.activate_source(first_id))
            assert_source_state(first_expected)
            self.assertTrue(window.activate_source(second_id))
            assert_source_state(second_expected)
        restore_apply.assert_not_called()
        self.assertEqual(len(restore_commits), 0)

    def test_switching_clears_pending_denoise_but_keeps_the_configuration(self):
        from bandscope.processing.denoise_engines import DenoiseEngines

        methods = [DenoiseEngines.SG_METHOD_NAME]
        first_id = self.load_first()
        self.window.global_denoise_methods = list(methods)
        self.window.load_data(str(self.second_path))
        second_id = self.window.source_manager.active_id
        self.window._pending_denoise_signature = "pending-signature"
        self.window._pending_denoise_methods = list(methods)

        # 切走使未完成去噪失效，但配置本身保留在各自的数据源里。
        self.window.activate_source(first_id)
        self.assertEqual(self.window.global_denoise_methods, methods)
        self.window.activate_source(second_id)
        self.assertIsNone(self.window._pending_denoise_signature)
        self.assertIsNone(self.window._pending_denoise_methods)

    def test_switching_between_different_shapes_restores_the_time_range(self):
        shapes = {
            "small": (5, 6, 7, 3),
            "larger": (6, 7, 8, 6),
        }
        paths = {}
        for name, shape in shapes.items():
            path = Path(self.temp.name) / f"{name}.npz"
            data = np.arange(np.prod(shape), dtype=np.float32).reshape(shape)
            np.savez(
                path,
                sample=data,
                kx=np.linspace(-1, 1, shape[0]),
                ky=np.linspace(-2, 2, shape[1]),
                E=np.linspace(-1, 1, shape[2]),
                time=np.linspace(0, 30, shape[3]),
                axis_mapping_version=1,
                axis_order=np.array(["X", "Y", "E", "T"]),
            )
            paths[name] = path

        self.assertTrue(self.window.load_data(str(paths["small"])))
        small_id = self.window.source_manager.active_id
        self.assertTrue(self.window.load_data(str(paths["larger"])))
        larger_id = self.window.source_manager.active_id
        self.assertEqual(self.window.timeline_bar.slider_time.maximum(), 5)
        self.window.timeline_bar.slider_time.setValue(4)

        self.assertTrue(self.window.activate_source(small_id))
        # 时间轴长度不同的数据源：滑条范围按本源重建，帧号仍是本源上次的值。
        self.assertEqual(self.window.timeline_bar.slider_time.maximum(), 2)
        self.assertEqual(self.window.timeline_bar.slider_time.value(), 0)

        self.assertTrue(self.window.activate_source(larger_id))
        self.assertEqual(self.window.timeline_bar.slider_time.maximum(), 5)
        self.assertEqual(self.window.timeline_bar.slider_time.value(), 4)

    def test_closing_a_source_selects_the_previous_one_and_keeps_the_rest(self):
        first_id = self.load_first()
        self.window.load_data(str(self.second_path))
        second_id = self.window.source_manager.active_id
        self.window.load_data(str(self.second_path))
        third_id = self.window.source_manager.active_id
        self.assertEqual(len(self.window.source_manager), 3)

        self.assertTrue(self.window.close_source(third_id))
        self.assertEqual(self.window.source_manager.active_id, second_id)
        self.assertEqual(self.window.source_manager.session_ids(), [first_id, second_id])

        self.assertTrue(self.window.close_source(second_id))
        self.assertEqual(self.window.source_manager.active_id, first_id)

    def test_closing_the_last_source_returns_to_the_unloaded_window(self):
        self.load_first()
        session_id = self.window.source_manager.active_id
        pages = set(self.window.left_workspace.page_specs)

        self.assertTrue(self.window.close_source(session_id))

        self.assertEqual(len(self.window.source_manager), 0)
        self.assertIsNone(self.window.source_manager.active_id)
        self.assertIsNone(self.window.core.raw_data)
        self.assertIsNone(self.window.original_raw_data)
        self.assertEqual(self.window.data_scopes, {})
        self.assertTrue(self.window.source_switcher_bar.isHidden())
        # 未加载界面保留一个不可删除的占位根页面。
        self.assertEqual(len(self.window.left_workspace.page_specs), 1)
        placeholder = self.window.left_workspace.home_spec()
        self.assertFalse(placeholder.closeable)
        for page_id in pages:
            self.assertIsNone(self.window.source_manager.owner_of(page_id))

    def test_deleting_the_root_page_closes_the_whole_source(self):
        self.load_first()
        session_id = self.window.source_manager.active_id
        home = self.window.left_workspace.home_page_id
        self.window.left_workspace.add_page(
            AnalysisPageSpec(
                page_id=self.window._make_page_id(),
                title="结果",
                page_kind="time_integral",
                source_module="test",
                source_page_id=home,
                params={"t_low": 0, "t_up": 1},
            )
        )
        child = self.window.left_workspace.current_page_id

        self.assertTrue(self.window.left_workspace.delete_page(home))

        self.assertIsNone(self.window.source_manager.get(session_id))
        self.assertIsNone(self.window.source_manager.owner_of(child))
        self.assertIsNone(self.window.core.raw_data)
        self.assertEqual(len(self.window.left_workspace.page_specs), 1)

    def test_alias_edit_is_applied_to_the_switcher_and_dedupes(self):
        first_id = self.load_first()
        self.window.load_data(str(self.second_path))
        second_id = self.window.source_manager.active_id

        self.window._commit_source_alias(second_id, "第一份")
        self.assertEqual(self.window.source_manager.alias_for(second_id), "第一份")
        self.assertEqual(
            self.window.source_switcher_bar.items(),
            [(first_id, "first"), (second_id, "第一份")],
        )

        self.window._commit_source_alias(second_id, "")
        self.assertEqual(self.window.source_manager.alias_for(second_id), "second")

        self.window._commit_source_alias(second_id, "first")
        self.assertEqual(self.window.source_manager.alias_for(second_id), "first_2")

    def test_failed_load_keeps_every_existing_source(self):
        first_id = self.load_first()
        broken = Path(self.temp.name) / "broken.npz"
        broken.write_text("not an npz", encoding="utf-8")
        core = self.window.core
        pages = set(self.window.left_workspace.page_specs)

        with patch.object(self.window, "_show_message") as message:
            self.assertFalse(self.window.load_data(str(broken)))
        message.assert_called_once()

        self.assertEqual(self.window.source_manager.session_ids(), [first_id])
        self.assertIs(self.window.core, core)
        self.assertEqual(set(self.window.left_workspace.page_specs), pages)

    def test_scope_cache_budget_is_shared_between_sources(self):
        self.load_first()
        self.window.load_data(str(self.second_path))
        caches = []
        for session in self.window.source_manager:
            cache = session.state.get("_scope_data_cache")
            if cache is not None:
                caches.append(cache)
        active_cache = self.window._scope_data_cache
        if all(cache is not active_cache for cache in caches):
            caches.append(active_cache)
        total = sum(cache.max_bytes for cache in caches)
        self.assertLessEqual(total, recommended_host_cache_budget())
        self.assertTrue(all(cache.max_bytes <= recommended_host_cache_budget() for cache in caches))

    def test_view_recipe_import_adds_a_source_with_fresh_page_ids(self):
        first_id = self.load_first()
        document = capture_snapshot(self.window).view_recipe
        self.assertIsNotNone(document)
        recipe_path = Path(self.temp.name) / "figure.png.bsview.json"
        recipe_path.write_text(ViewRecipeDocument(document).dumps(), encoding="utf-8")
        old_home = self.window.left_workspace.home_page_id

        self.assertTrue(self.window._load_view_recipe(
            recipe_path, confirm=False, relocate=lambda _: str(self.first_path)
        ))

        manager = self.window.source_manager
        self.assertEqual(len(manager), 2)
        active = manager.active()
        self.assertEqual(active.entry_kind, ENTRY_VIEW_RECIPE)
        self.assertEqual(Path(active.primary_path).resolve(), self.first_path.resolve())
        new_home = self.window.left_workspace.home_page_id
        self.assertNotEqual(new_home, old_home)
        self.assertEqual(self.window.left_workspace.home_spec().title, "figure.png")
        # 旧会话仍持有它自己的页面，两个工作区的页面 ID 不重叠。
        self.assertEqual(manager.owner_of(old_home), first_id)
        self.assertEqual(manager.owner_of(new_home), active.session_id)

        # 同一个复现文件再打开一次：仍是新增数据源，页面 ID 再次重新分配。
        first_import_pages = set(self.window.left_workspace.page_specs)
        self.assertTrue(self.window._load_view_recipe(
            recipe_path, confirm=False, relocate=lambda _: str(self.first_path)
        ))
        self.assertEqual(len(manager), 3)
        self.assertEqual(manager.alias_for(manager.active_id), "figure.png_2")
        self.assertEqual(self.window.left_workspace.home_spec().title, "figure.png_2")
        self.assertFalse(first_import_pages & set(self.window.left_workspace.page_specs))
        for page_id in first_import_pages:
            self.assertIsNotNone(manager.owner_of(page_id))


    def test_page_and_source_roundtrips_share_one_page_selection_record(self):
        """两源三页往返：色阶、框选与活动框来自同一份页级选区记录。"""
        window = self.window
        workspace = window.left_workspace
        controller = window.selection_controller
        record = controller.page_selections
        sliders = (
            window.page_render.s_low,
            window.page_render.s_gamma,
            window.page_render.s_up,
        )

        def set_levels(levels):
            for slider, value in zip(sliders, levels):
                slider.setValue(value)
            window.page_render.s_cmap_low.setValue(levels[0] * 10)
            window.page_render.s_cmap_high.setValue(levels[2] * 10)

        def current_levels():
            return tuple(float(value) for value in window._get_display_levels())

        def inset(selection, fraction):
            bounds = []
            for low, high in zip(selection.bounds[::2], selection.bounds[1::2]):
                pad = (high - low) * fraction
                bounds.extend((low + pad, high - pad))
            return replace(selection, bounds=tuple(bounds))

        def add_box(page_id, name, fraction):
            """在当前页用框选工具新建一个盒框，再给它改名、换一个范围。"""
            context = window.current_render_context
            controller.activate(page_id, context)
            selection_id = controller.add_selection(context)
            current = dict(controller.selections_for_page())[selection_id]
            controller.update_selection(selection_id, inset(current, fraction))
            controller.set_name(selection_id, name)
            return selection_id

        def snapshot(page_id):
            return tuple(
                (entry.selection_id, entry.name, entry.selection)
                for entry in record.entries_for_page(page_id)
            )

        def rename_active_box(text):
            """走浮窗的区域名称输入框给当前活动框改名。"""
            edit = controller.popup.name_edit
            edit.setText(text)
            edit.textEdited.emit(text)

        # 1. 甲的原始页、甲的派生页、乙的原始页：三页各有自己的色阶与 Z1、Z2。
        first_id = self.load_first()
        first_home = workspace.home_page_id
        set_levels((11, 61, 81))
        self.assertEqual(add_box(first_home, "甲原-1", .10), 1)
        self.assertEqual(add_box(first_home, "甲原-2", .20), 2)
        self.assertTrue(controller.activate_selection(1, notify=False))

        derived = window._build_axis_integral_spec()
        workspace.add_page(derived)
        set_levels((21, 71, 91))
        self.assertEqual(add_box(derived.page_id, "甲派-1", .15), 1)
        self.assertEqual(add_box(derived.page_id, "甲派-2", .25), 2)
        self.assertEqual(add_box(derived.page_id, "甲派-3", .30), 3)
        self.assertTrue(controller.activate_selection(2, notify=False))

        self.assertTrue(window.load_data(str(self.second_path)))
        second_id = window.source_manager.active_id
        second_home = workspace.home_page_id
        set_levels((31, 66, 86))
        self.assertEqual(add_box(second_home, "乙-1", .12), 1)
        self.assertEqual(add_box(second_home, "乙-2", .22), 2)

        first_home_boxes = snapshot(first_home)
        derived_boxes = snapshot(derived.page_id)
        second_home_boxes = snapshot(second_home)
        self.assertEqual([box[0] for box in first_home_boxes], [1, 2])
        self.assertEqual([box[0] for box in derived_boxes], [1, 2, 3])
        self.assertEqual([box[0] for box in second_home_boxes], [1, 2])
        # 同号框的名称和范围在三页上各不相同。
        self.assertEqual(
            [box[1] for box in (*first_home_boxes, *derived_boxes, *second_home_boxes)],
            ["甲原-1", "甲原-2", "甲派-1", "甲派-2", "甲派-3", "乙-1", "乙-2"],
        )
        self.assertEqual(
            len({box[2].bounds for box in (*first_home_boxes, *derived_boxes, *second_home_boxes)}),
            7,
        )

        # 2. 甲派生页 → 甲原始页 → 甲派生页；切到乙给 Z2 改名，再切回甲。
        self.assertTrue(window.activate_source(first_id))
        self.assertEqual(workspace.current_page_id, derived.page_id)
        workspace.activate_page(first_home)
        workspace.activate_page(derived.page_id)
        self.assertTrue(window.activate_source(second_id))
        self.assertEqual(controller.page_id, second_home)
        self.assertEqual(controller.active_selection_id, 2)
        rename_active_box("乙-2 改名")
        self.assertTrue(window.activate_source(first_id))

        self.assertEqual(workspace.current_page_id, derived.page_id)
        self.assertEqual(current_levels(), (21, 71, 91))
        self.assertEqual(snapshot(derived.page_id), derived_boxes)
        self.assertEqual(controller.active_selection_id, 2)
        self.assertEqual(
            controller.selection, record.entry(derived.page_id, 2).selection
        )

        # 3. 工具改名只落到这一页；数据对象改后台页不影响当前页的绑定。
        rename_active_box("甲派-2 改名")
        self.assertEqual(record.entry(derived.page_id, 2).name, "甲派-2 改名")
        self.assertEqual(record.entry(first_home, 2).name, "甲原-2")
        self.assertEqual(record.entry(second_home, 2).name, "乙-2 改名")

        moved = inset(record.entry(second_home, 2).selection, .35)
        self.assertTrue(record.replace_selection(second_home, 2, moved))
        self.assertEqual(controller.active_selection_id, 2)
        self.assertEqual(
            controller.selection, record.entry(derived.page_id, 2).selection
        )
        self.assertEqual(controller.popup.title_label.text(), "框选范围 甲派-2 改名")
        self.assertEqual(controller.popup.name_edit.text(), "甲派-2 改名")

        # 4. 切到甲原始页和乙页：界面显示的仍是同一份记录；关掉后台源只清乙。
        workspace.activate_page(first_home)
        self.assertEqual(current_levels(), (11, 61, 81))
        self.assertEqual(snapshot(first_home), first_home_boxes)
        self.assertEqual(controller.active_selection_id, 1)

        self.assertTrue(window.activate_source(second_id))
        self.assertEqual(workspace.current_page_id, second_home)
        self.assertEqual(current_levels(), (31, 66, 86))
        self.assertEqual(controller.page_id, second_home)
        self.assertEqual(controller.active_selection_id, 2)
        self.assertEqual(controller.popup.title_label.text(), "框选范围 乙-2 改名")
        self.assertEqual(controller.popup.name_edit.text(), "乙-2 改名")
        self.assertEqual(controller.selection.bounds, moved.bounds)
        self.assertEqual(snapshot(second_home)[1][2], moved)
        # 真实渲染链路还会带着真实上下文再激活一次：视图与坐标轴没变，盒框不能被整页清掉。
        controller.activate(second_home, window.current_render_context)
        self.assertEqual(controller.selection.bounds, moved.bounds)
        self.assertEqual(controller.popup.title_label.text(), "框选范围 乙-2 改名")

        self.assertTrue(window.activate_source(first_id))
        workspace.activate_page(derived.page_id)
        renamed_derived_boxes = tuple(
            (selection_id, "甲派-2 改名" if selection_id == 2 else name, selection)
            for selection_id, name, selection in derived_boxes
        )
        self.assertEqual(current_levels(), (21, 71, 91))
        self.assertEqual(snapshot(derived.page_id), renamed_derived_boxes)
        self.assertEqual(controller.active_selection_id, 2)
        controller.activate(derived.page_id, window.current_render_context)
        self.assertEqual(snapshot(derived.page_id), renamed_derived_boxes)
        self.assertEqual(controller.active_selection_id, 2)

        self.assertTrue(window.close_source(second_id))
        self.assertEqual(record.entries_for_page(second_home), ())
        self.assertIsNone(record.active_id(second_home))
        self.assertEqual(snapshot(first_home), first_home_boxes)
        self.assertEqual(snapshot(derived.page_id), renamed_derived_boxes)

if __name__ == "__main__":
    unittest.main()
