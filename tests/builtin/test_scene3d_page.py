"""三维场景页的无源载荷、复制、导出与视图生命周期。"""
from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.builtin.display_controls import scene3d_page
from bandscope.builtin.display_controls.entry import build_agent_tools
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.services import PageRecord
from bandscope.rendering import scene3d


class ScenePageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.provider = scene3d_page.Scene3DPageProvider()
        self.params = {"scene": {"objects": [
            {"type": "box", "size": [3, 4, 5], "name": "塔楼"},
        ]}}
        params = self.provider.create_initial_params({"params": self.params}, None)
        self.page = PageRecord(
            page_id="page", source_id=None, parent_page_id=None,
            page_kind=self.provider.page_kind, owner_plugin_id="builtin.display_controls",
            title="场景", provenance={"params": params},
        )

    def test_validate_both_create_and_restore(self):
        for params in ({}, {"scene": {"objects": []}}, {"scene": {"objects": [{"type": "python"}]}}):
            with self.subTest(params=params):
                with self.assertRaisesRegex(ValueError, "scene"):
                    self.provider.create_initial_params({"params": params}, None)
                with self.assertRaisesRegex(ValueError, "scene"):
                    self.provider.deserialize_page(params, 1)

    def test_json_round_trip_and_copy_are_independent(self):
        self.params["scene"]["objects"][0]["size"][0] = 8
        serialized = self.provider.serialize_page(self.page)
        self.assertEqual(serialized["scene"]["objects"][0]["size"], [3, 4, 5])
        payload = self.provider.export_payload(self.page, "json", None)
        self.assertEqual(json.loads(payload.text), serialized)
        copy = self.provider.deserialize_page(serialized, 1)
        self.assertEqual(copy, serialized)
        copy["scene"]["objects"][0]["size"][0] = 100
        self.assertEqual(self.provider.serialize_page(self.page), serialized)
        with self.assertRaises(BandScopeError) as raised:
            self.provider.export_payload(self.page, "npz", None)
        self.assertEqual(raised.exception.code, ErrorCode.UNSUPPORTED_FORMAT)

    def test_export_metadata_counts_instanced_shapes(self):
        self.params["scene"]["objects"][0]["repeat"] = {"count": 4, "offset": [5, 0, 0]}
        page = replace(self.page, provenance={"params": self.params})
        self.assertEqual(self.provider.export_content_summary(page), {"object_count": 1, "instance_count": 4})
        self.assertEqual(self.provider.export_dialog_info(page)["data_formats"], ("json", "png"))

    def test_camera_tools_read_actual_view_and_do_not_write_other_views(self):
        workspace = Mock()
        workspace.get_page.return_value = self.page
        workspace.list_views.return_value = []
        ctx = Mock()
        ctx.get_service.return_value = workspace
        controls = Mock()
        actions = {tool.tool_id.split(":")[-1]: tool.handler
                   for tool in build_agent_tools(ctx, controls, self.provider)}
        target = {"page_id": self.page.page_id}
        self.assertFalse(actions["get_view_state"](target)["view_opened"])
        self.assertEqual(actions["set_camera_preset"]({**target, "preset": "xy"})["code"], "view_not_found")
        with patch.dict("os.environ", QT_QPA_PLATFORM="offscreen"):
            view = self.provider.create_view_controller("v", self.page, None, None)
        self.addCleanup(view.dispose)
        workspace.list_views.return_value = [SimpleNamespace(page_id=self.page.page_id, view_id="v")]
        initial = actions["get_view_state"](target)
        self.assertTrue(initial["view_opened"])
        self.assertGreater(initial["camera_pose"]["distance"], 0.0)
        self.assertEqual(actions["set_camera_pose"](
            {**target, "view_id": "other", "distance": 30})["code"], "view_not_found")
        self.assertEqual(actions["get_view_state"](target), initial)
        patch_pose = {"azimuth": 35, "elevation": 25, "roll": 7, "distance": 20}
        changed = actions["set_camera_pose"]({**target, **patch_pose})
        self.assertTrue(changed["ok"], changed)
        for key, value in patch_pose.items():
            self.assertAlmostEqual(changed["camera_pose"][key], value)
        self.assertFalse(changed["scene_camera"]["fit"])
        self.assertEqual(changed["scene_camera"]["target"], initial["scene_camera"]["target"])
        self.assertEqual(changed["scene_camera"], self.provider.serialize_page(self.page)["scene"]["camera"])
        top = actions["set_camera_preset"]({**target, "preset": "xy"})
        self.assertAlmostEqual(top["camera_pose"]["elevation"], 90.0)
        self.assertAlmostEqual(top["camera_pose"]["distance"], 20.0)
        self.assertEqual(top["scene_camera"], actions["get_view_state"](target)["scene_camera"])
        self.assertEqual(actions["set_display_style"]({**target, "colormap": "gray"})["code"],
                         "unsupported_page_kind")
        controls.set_camera_pose.assert_not_called()
        controls.apply_camera_preset.assert_not_called()

    def test_non_native_view_round_trip(self):
        with patch.dict("os.environ", QT_QPA_PLATFORM="offscreen"):
            view = self.provider.create_view_controller("v", self.page, None, None)
        self.addCleanup(view.dispose)
        self.assertIsNone(view.plotter)
        self.assertIsInstance(view.widget(), QWidget)
        camera = {"position": [8, 5, 4], "target": [0, 0, 0], "up": [0, 0, 1], "fit": False}
        view.restore_view_state({"camera": camera})
        view.on_page_updated(replace(self.page, title="新标题"))
        self.assertEqual(view.export_view_state(), {"camera": camera})
        with self.assertRaises(ValueError):
            view.restore_view_state({"camera": {"position": [0, 0, 0]}})
        self.assertEqual(view.export_view_state(), {"camera": camera})

    def test_native_adapter_preserves_user_camera_and_releases_plotter(self):
        # Qt 离屏测试只使用 QWidget 替身，原生窗口另行验收。
        class Plotter(QWidget):
            def __init__(self, parent, **kwargs):
                super().__init__(parent)
                self.camera_position = [[7, 8, 9], [0, 0, 0], [0, 0, 1]]
                self.render = Mock()
                self.close = Mock()
                self.reset_camera_clipping_range = Mock()

        with (
            patch.object(scene3d_page, "_native_platform", return_value=True),
            patch.dict("sys.modules", {"pyvistaqt": Mock(QtInteractor=Plotter)}),
            patch.object(scene3d, "render_scene") as render,
            patch.object(scene3d, "scene_png", return_value=b"image") as png,
        ):
            view = self.provider.create_view_controller("v", self.page, None, None)
            self.addCleanup(view.dispose)
            plotter = view.plotter
            self.assertIs(plotter, view.widget().findChild(QWidget, "bandscope_scene3d_plotter"))
            view.on_page_updated(replace(self.page, title="改名"))
            self.assertEqual(render.call_count, 1)
            view.restore_view_state({"camera": {"position": [12, 8, 6]}})
            self.assertEqual(plotter.camera_position[0], [12, 8, 6])
            plotter.camera_position[0] = [15, 8, 6]
            payload = self.provider.export_payload(self.page, "png", None)
            self.assertEqual(payload.data, b"image")
            self.assertEqual(png.call_args.args[0]["camera"]["position"], [15, 8, 6])
            self.assertNotIn("camera", self.page.provenance["params"]["scene"])
            other = replace(self.page, provenance={"params": {"scene": {
                "objects": [{"type": "sphere", "radius": 3}],
            }}})
            view.on_page_updated(other)
            self.assertEqual(render.call_count, 2)
            view.dispose()
            view.dispose()
            plotter.close.assert_called_once()
            self.assertIsNone(view.plotter)
