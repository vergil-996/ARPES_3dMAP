"""绘制比例窗口的四图显示映射、区间定位和三维交互。"""
import unittest
from unittest.mock import patch

import numpy as np
from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.data.drawing_ratio_preview import BoxPreview, RatioDisplay, _composite_volume
from bandscope.core.display_style import legacy_display_style, new_display_style
from bandscope.processing.local_enhancement import resolve_display
from bandscope.rendering import slice_locator as locator
from bandscope.rendering.color_mapping import get_colormap, snapshot_colormap
from tests.support.pixels import render_unit_image


class RatioDisplayTests(unittest.TestCase):
    def test_mapping_matches_home_transfer_and_preserves_slice_orientation(self):
        volume = np.linspace(-3, 9, 120, dtype=np.float32).reshape(4, 5, 6)
        volume[1, 2, 3] = np.nan
        style = new_display_style(
            levels=(10, 61, 85), colormap_range=(0.14, 0.79),
            opacity_points=((0, 0), (0.3, 0.25), (0.8, 0.95), (1, 1)),
            opacity_interpolation="smooth",
        )
        locked = (-7, 13)
        display = RatioDisplay(volume, {
            "display_style": style, "colormap": "viridis",
            "local_enhancement": {"background_locked_range": locked},
        })
        fields = resolve_display(
            {"view": "3d", "data": volume, "spacing": (1., 2., 3.)},
            {"background": style, "regions": []}, background_locked_range=locked,
        )
        colors, alpha = display.volume_channels(volume)
        expected = get_colormap("viridis")(fields["color"], bytes=True)
        np.testing.assert_array_equal(colors, expected)
        np.testing.assert_allclose(alpha, fields["alpha"])
        image = display.rgba(volume[:, :, 3])
        self.assertEqual(image.shape, (4, 5, 4))
        self.assertEqual(image.dtype, np.uint8)
        np.testing.assert_array_equal(image[:, :, :3], expected[:, :, 3, :3])
        self.assertEqual(image[1, 2, 3], 0)
        self.assertEqual(image[0, 0, 3], 255)

    def test_frozen_palette_and_legacy_opacity(self):
        data = np.array([0., 0.1, 1.]).reshape(1, 1, 3)
        display = RatioDisplay(data, {
            "colormap": "missing_user_palette", "colormap_snapshot": snapshot_colormap("winter"),
            "display_style": legacy_display_style(opacity_mode="log"),
        })
        colors, alpha = display.volume_channels(data)
        np.testing.assert_array_equal(colors, get_colormap("winter")(data, bytes=True))
        np.testing.assert_allclose(alpha.ravel(), [0., 0.157, 1.])

    def test_uniform_opacity_uses_full_resolution_reference_distance(self):
        lengths = (20., 20., 20.)
        frame = locator.LocatorFrame((0, 0, 0), lengths, (2, 2, 2), (1, 1, 1), (2, 2, 2))
        camera = locator.camera_spec(frame, azimuth=0., elevation=0.)
        projection = locator.parallel_projection(camera, (128, 128))
        # 宽 20 的体沿 X 正视。完整 21³ 网格的不透明度参考距离为 sqrt(3)。
        for count in (4, 10, 21):
            colors = np.full((count, count, count, 4), 255, dtype=np.uint8)
            alpha = np.full(colors.shape[:3], 0.05, dtype=np.float32)
            image = _composite_volume((colors, alpha), projection, (1, 0, 0), lengths, (21, 21, 21))
            self.assertAlmostEqual(
                image.pixelColor(64, 64).alphaF(), 1. - 0.95 ** (20 / np.sqrt(3)), delta=0.025,
            )
            self.assertEqual(image.pixelColor(0, 0).alpha(), 0)

    def test_thin_volume_preserves_weak_opacity_without_gaps(self):
        lengths = (20., 0.1, 20.)
        shape = (21, 21, 21)
        frame = locator.LocatorFrame((0, 0, 0), lengths, (2, 2, 2), (1, 1, 1), (2, 2, 2))
        camera = locator.camera_spec(frame, azimuth=30., elevation=0.)
        direction, _ = locator.default_orientation(azimuth=30., elevation=0.)
        projection = locator.parallel_projection(camera, (256, 256))
        colors = np.full(shape + (4,), 255, dtype=np.uint8)
        alpha = np.full(shape, 0.1, dtype=np.float32)
        image = _composite_volume((colors, alpha), projection, direction, lengths, shape)
        # 单层消光不到一个 8 位步长。整个薄片仍应连续可见。
        expected = 1. - 0.9 ** (0.1 / direction[1] / (np.linalg.norm(lengths) / 20))
        for x in range(110, 147, 3):
            self.assertAlmostEqual(image.pixelColor(x, 128).alphaF(), expected, delta=0.002)


class BoxPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.box = BoxPreview()
        self.box.resize(450, 275)
        self.addCleanup(self.box.close)
        data = np.arange(9 * 10 * 11, dtype=np.float32).reshape(9, 10, 11)
        self.scene = dict(
            volume=data, full_shape=data.shape, display=RatioDisplay(data, {}),
            lengths=(160., 120., 200.), labels=("X", "Y", "E"),
            planes=((0.1, 0.2), (0.4, 0.4), (0.7, 0.95)), active_axis=2,
        )

    def test_cached_volume_and_single_or_paired_planes_follow_normal(self):
        self.box.set_scene(**self.scene)
        frame = self.box._frame
        with patch.object(locator, "downsample_volume", wraps=locator.downsample_volume) as sample:
            with patch.object(locator.LocatorFrame, "plate_corners", autospec=True,
                              side_effect=locator.LocatorFrame.plate_corners) as draw:
                render_unit_image(self.box)
                self.assertEqual([call.args[1:] for call in draw.call_args_list], [
                    (0, 0.1), (0, 0.2), (1, 0.4), (2, 0.7), (2, 0.95),
                ])
            before = self.box._image
            self.scene.update(active_axis=0, planes=((0., 1.), (0., 0.), (0., 0.)))
            self.box.set_scene(**self.scene)
            render_unit_image(self.box)
            self.assertIs(self.box._image, before)
            self.scene.update(lengths=(300., 120., 200.))
            self.box.set_scene(**self.scene)
            render_unit_image(self.box)
            self.assertIsNot(self.box._image, before)
            self.assertEqual(sample.call_count, 1)
            self.assertNotEqual(frame, self.box._frame)
            self.scene.update(display=RatioDisplay(self.scene["volume"], {"colormap": "winter"}))
            self.box.set_scene(**self.scene)
            render_unit_image(self.box)
            self.assertEqual(sample.call_count, 1)
            self.scene.update(volume=self.scene["volume"].copy())
            self.box.set_scene(**self.scene)
            render_unit_image(self.box)
            self.assertEqual(sample.call_count, 2)

    def test_drag_projects_immediately_then_stops_on_hide(self):
        self.box.set_scene(**self.scene)
        self.box.show()
        render_unit_image(self.box)
        before = self.box._projection.matrix.copy()
        committed = []
        self.box.cameraCommitted.connect(lambda *args: committed.append(args))
        for kind, x, button, buttons in (
            (QEvent.MouseButtonPress, 20, Qt.LeftButton, Qt.LeftButton),
            (QEvent.MouseMove, 90, Qt.NoButton, Qt.LeftButton),
            (QEvent.MouseButtonRelease, 90, Qt.LeftButton, Qt.NoButton),
        ):
            self.app.sendEvent(self.box, QMouseEvent(kind, QPointF(x, 90), button, buttons, Qt.NoModifier))
            if kind == QEvent.MouseMove:
                render_unit_image(self.box)
                self.assertFalse(np.allclose(before, self.box._projection.matrix))
        self.assertEqual(committed, [self.box.angles()])
        self.assertTrue(self.box._render_timer.isActive())
        self.box.hide()
        self.assertFalse(self.box._render_timer.isActive())
        self.box.set_angles(20, 25)
        self.assertFalse(self.box._render_timer.isActive())
        np.testing.assert_allclose(self.box.angles(), (20, 25))
