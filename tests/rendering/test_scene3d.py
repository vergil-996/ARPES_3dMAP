"""Scene snapshot and real VTK geometry tests without a native render window."""
import json
import unittest
from unittest.mock import Mock, patch

import numpy as np

from bandscope.rendering.scene3d import (
    default_scene_camera, fit_scene_camera, normalize_scene, render_scene, scene_png,
)


class SceneValidationTests(unittest.TestCase):
    def test_snapshot_is_idempotent_and_not_shared(self):
        scene = {
            "objects": [{"type": "box", "size": [1, 2, 3], "repeat": {"count": 3, "offset": [3, 0, 0]}}],
            "camera": {"position": [0, 0, 5]},
            "lights": [{"position": [1, 1, 3]}],
        }
        normalized = normalize_scene(scene)
        self.assertEqual(normalized["camera"]["up"], [0, 1, 0])
        self.assertEqual(normalize_scene(json.loads(json.dumps(normalized))), normalized)
        scene["objects"][0]["size"][1] = 99
        scene["objects"][0]["repeat"]["offset"][0] = 99
        self.assertEqual(normalized["objects"][0]["size"], [1, 2, 3])
        self.assertEqual(normalized["objects"][0]["repeat"]["offset"], [3, 0, 0])

    def test_bad_arguments_do_not_clear_existing_view(self):
        valid = {"type": "sphere", "radius": 1}
        for bad, field in (
            ({"code": "no", "objects": [valid]}, "scene.code"),
            ({"objects": []}, "scene.objects"),
            ({"objects": [valid], "ambient_occlusion": 1}, "ambient_occlusion"),
            ({"objects": [dict(valid, file="x.obj")]}, "objects[0].file"),
            ({"objects": [dict(valid, radius=True)]}, "radius"),
            ({"objects": [dict(valid, radius=float("nan"))]}, "radius"),
            ({"objects": [dict(valid, center=[float("inf"), 0, 0])]}, "center"),
            ({"objects": [dict(valid, color="red")]}, "color"),
            ({"objects": [dict(valid, specular=1.2)]}, "specular"),
            ({"objects": [dict(valid, opacity=-0.5)]}, "opacity"),
            ({"objects": [{"type": "box", "size": [1, 0, 3]}]}, "size"),
            ({"objects": [{"type": "cone", "radius": 2, "height": 3, "direction": [0] * 3}]}, "direction"),
            ({"objects": [{"type": "arrow", "start": [0] * 3, "end": [0] * 3}]}, "end"),
            ({"objects": [{"type": "polyline", "points": [[0] * 3]}]}, "points"),
            ({"objects": [valid], "camera": {"position": [0] * 3}}, "camera.position"),
            ({"objects": [valid], "camera": {"position": [1, 2, 3], "up": [2, 4, 6]}}, "camera.up"),
            ({"objects": [valid], "camera": {"position": [1, 2, 3], "fit": "false"}}, "camera.fit"),
            ({"objects": [valid], "lights": [{"position": [1] * 3, "intensity": -1}]}, "lights[0].intensity"),
        ):
            with self.subTest(field=field):
                plotter = Mock()
                with self.assertRaises(ValueError) as error:
                    render_scene(plotter, bad)
                self.assertIn(field, str(error.exception))
                plotter.clear.assert_not_called()

    def test_connectivity_and_expansion_budgets(self):
        for bad in ([0, 1], [0, 1, 2, 0], [0, 0, 1], [0, 1, 3], [0, 1, -1], [0, True, 2]):
            mesh = {"type": "mesh", "vertices": np.eye(3).tolist(), "faces": [bad]}
            with self.subTest(face=bad), self.assertRaisesRegex(ValueError, "faces"):
                normalize_scene({"objects": [mesh]})
        repeat = {"count": 256, "offset": [1, 0, 0]}
        for objects in (
            [{"type": "sphere", "radius": 1, "repeat": repeat}] * 2,
            [{"type": "box", "size": [1] * 3, "repeat": repeat}] * 5,
            [{"type": "points", "points": [[0] * 3] * 400, "repeat": repeat}],
            [{"type": "label", "text": "A", "position": [0] * 3, "repeat": repeat}],
        ):
            with self.subTest(kind=objects[0]["type"]), self.assertRaises(ValueError):
                normalize_scene({"objects": objects})


class SceneGeometryTests(unittest.TestCase):
    @staticmethod
    def _plotter():
        plotter = Mock(window_size=(800, 600))
        plotter.camera.GetViewAngle.return_value = 30
        return plotter

    def test_world_space_repeat_after_local_rotation_and_refit(self):
        from vtkmodules.vtkRenderingCore import vtkActor, vtkPolyDataMapper

        plotter = self._plotter()
        render_scene(plotter, {"objects": [{
            "type": "box", "size": [4, 2, 1], "center": [2, 0, 1], "rotation": [0, 0, 90],
            "color": "#987654", "opacity": 0.8, "repeat": {"count": 5, "offset": [3, 0, 0]},
        }]})
        self.assertEqual(plotter.add_mesh.call_count, 1)
        call = plotter.add_mesh.call_args
        mesh = call.args[0]
        np.testing.assert_allclose(mesh.bounds, [1, 15, -2, 2, 0.5, 1.5], atol=1e-5)
        self.assertEqual(call.kwargs["color"], "#987654")
        self.assertEqual(call.kwargs["opacity"], 0.8)
        first = plotter.camera_position
        actor = vtkActor()
        mapper = vtkPolyDataMapper()
        mapper.SetInputData(mesh)
        actor.SetMapper(mapper)
        plotter.renderer.actors = {"box": actor}
        plotter.window_size = (320, 800)
        fit_scene_camera(plotter)
        second = plotter.camera_position
        np.testing.assert_allclose(second[1], [8, 0, 1], atol=1e-5)
        self.assertGreater(np.linalg.norm(np.subtract(*second[:2])), np.linalg.norm(np.subtract(*first[:2])))

    def test_all_types_and_camera(self):
        plotter = self._plotter()
        vertices = np.eye(3).tolist()
        camera = {"position": [2, 5, 3], "target": [0, 0, 0], "up": [0, 0, 1]}
        render_scene(plotter, {"objects": [
            {"type": "points", "points": vertices},
            {"type": "polyline", "points": vertices, "width": 4},
            {"type": "mesh", "vertices": vertices, "faces": [[0, 1, 2]], "color": "#abcccc"},
            {"type": "sphere", "radius": 1},
            {"type": "cone", "height": 2, "radius": 1, "center": [0, 0, 2]},
            {"type": "cylinder", "height": 2, "radius": 1},
            {"type": "arrow", "start": [0, 0, 0], "end": [5, 0, 0]},
            {"type": "label", "text": "顶点", "position": [0, 0, 3]},
        ], "camera": dict(camera, fit=False), "lights": [{"position": [1, 1, 2]}]})
        self.assertEqual(plotter.camera_position, list(camera.values()))
        self.assertEqual(plotter.add_light.call_count, 1)
        self.assertEqual(plotter.renderer.add_actor.call_args.args[0].GetInput(), "顶点")
        points, line, triangle, solid = plotter.add_mesh.call_args_list
        self.assertEqual(points.args[0].n_points, 3)
        self.assertEqual(line.args[0].n_lines, 1)
        self.assertEqual(line.kwargs["line_width"], 4)
        self.assertEqual(triangle.args[0].faces.tolist(), [3, 0, 1, 2])
        np.testing.assert_allclose(solid.args[0].bounds, [-1, 5, -1, 1, -1, 3], atol=1e-5)

    def test_automatic_framing_keeps_direction_target_and_explicit_closeups(self):
        camera = {"position": [1, -3, 1], "target": [1, 1, 1], "up": [0, 0, 1]}
        scene = {"objects": [{"type": "box", "size": [8, 2, 2], "center": [1, 1, 1]}], "camera": camera}
        self.assertIs(normalize_scene(scene)["camera"]["fit"], True)
        pose = default_scene_camera(scene, 600, 600)
        self.assertIs(pose["fit"], False)
        self.assertEqual(pose["target"], camera["target"])
        x, y, z = pose["position"]
        self.assertEqual((x, z), (1, 1))
        # At the nearest face (y=0), the horizontal half-width includes the margin.
        self.assertAlmostEqual(-y * np.tan(np.deg2rad(15)), 4 * 1.20)
        plotter = self._plotter()
        plotter.window_size = (600, 600)
        render_scene(plotter, scene)
        self.assertEqual(plotter.camera_position[0], pose["position"])
        scene["camera"]["fit"] = False
        self.assertEqual(default_scene_camera(scene)["position"], camera["position"])
        scene["camera"].update(position=[1, -500, 1], fit=True)
        self.assertEqual(default_scene_camera(scene)["position"], camera["position"])

    def test_single_label_and_single_point_get_nonzero_eye_distance(self):
        for obj in ({"type": "label", "text": "A", "position": [4, 5, 6]},
                    {"type": "points", "points": [[4, 5, 6]]}):
            plotter = self._plotter()
            render_scene(plotter, {"objects": [obj]})
            eye, target, _ = plotter.camera_position
            self.assertEqual(target, [4, 5, 6])
            self.assertGreater(np.linalg.norm(np.subtract(eye, target)), 0)

    def test_ambient_occlusion_scales_and_does_not_leak_to_the_next_scene(self):
        plotter = self._plotter()
        scene = {"objects": [{"type": "box", "size": [1, 2, 2]}]}
        render_scene(plotter, dict(scene, ambient_occlusion=True))
        plotter.enable_ssao.assert_called_once_with(radius=0.09, bias=0.003, kernel_size=64, blur=True)
        plotter.reset_mock()
        render_scene(plotter, scene)
        plotter.disable_ssao.assert_called_once()
        plotter.enable_ssao.assert_not_called()
        for obj in ({"type": "label", "text": "A", "position": [0, 0, 0]},
                    {"type": "points", "points": [[1, 2, 3]]}):
            render_scene(plotter, {"objects": [obj], "ambient_occlusion": True})
            plotter.enable_ssao.assert_not_called()

    def test_export_always_releases_render_window(self):
        plotter = self._plotter()
        plotter.screenshot.side_effect = RuntimeError("export failed")
        with patch("pyvista.Plotter", return_value=plotter), self.assertRaisesRegex(RuntimeError, "export failed"):
            scene_png({"objects": [{"type": "sphere", "radius": 1}]})
        plotter.close.assert_called_once()
