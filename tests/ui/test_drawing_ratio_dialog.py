"""绘制比例弹窗：四图联动、橙色对角虚线、吸附与预览滑条。"""
import os
import tempfile
import unittest

import numpy as np
from PyQt5.QtCore import QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.core import drawing_ratio as ratio_model
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.ui.drawing_ratio_dialog import DrawingRatioDialog


class DrawingRatioDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self._process_deferred_deletes)
        self.raw = np.linspace(
            0.0, 1.0, num=6 * 5 * 4 * 3, dtype=np.float32
        ).reshape(6, 5, 4, 3)
        path = os.path.join(self.temp.name, "ratio.npz")
        np.savez(
            path,
            sample=self.raw,
            kx=np.linspace(-1.0, 1.0, 6),
            ky=np.linspace(-2.0, 2.0, 5),
            energy=np.linspace(-0.5, 0.5, 4),
            delay=np.asarray([0.0, 1.0, 2.0]),
            axis_order=np.asarray(["X", "Y", "E", "T"]),
            scan_type=np.asarray(["time"]),
            kx_unit=np.asarray(["Å⁻¹"]),
            ky_unit=np.asarray(["Å⁻¹"]),
        )
        self.core = AnalyzerCore()
        success, info = self.core.load_npz(path)
        self.assertTrue(success, info)

    def _process_deferred_deletes(self):
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.app.processEvents()

    def dialog(self, ratio=None):
        dialog = DrawingRatioDialog(self.core, ratio)
        dialog.show()
        self.app.processEvents()
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        return dialog

    def test_default_branch_is_pair_average_for_momentum_axes(self):
        dialog = self.dialog()
        self.assertEqual(dialog._default.branch, ratio_model.BRANCH_PAIR_AVERAGE)
        self.assertAlmostEqual(dialog._lengths[2],
                               0.5 * (dialog._lengths[0] + dialog._lengths[1]))

    def test_four_views_follow_one_ratio_state(self):
        dialog = self.dialog()
        dialog.ratio_spins["X"].setValue(2.0)
        self.app.processEvents()

        expected = ratio_model.world_lengths(
            dialog.ratio(), dialog._default.lengths
        )
        self.assertEqual(dialog._lengths, expected)
        self.assertEqual(dialog.preview._lengths, expected)

        coords = self.core.coords
        for key, axis in (("XY", 2), ("XZ", 1), ("YZ", 0)):
            view = dialog.slice_views[key]
            wanted = ratio_model.slice_aspect(axis, coords, expected)
            self.assertAlmostEqual(float(view.ax.get_aspect()), wanted, places=9)

    def test_every_axis_change_reaches_all_four_views(self):
        dialog = self.dialog()
        for axis in ratio_model.AXES:
            with self.subTest(axis=axis):
                dialog.ratio_spins[axis].setValue(1.5)
                self.app.processEvents()
                expected = ratio_model.world_lengths(
                    dialog.ratio(), dialog._default.lengths
                )
                self.assertEqual(dialog.preview._lengths, expected)
                self.assertAlmostEqual(
                    float(dialog.slice_views["XY"].ax.get_aspect()),
                    ratio_model.slice_aspect(2, self.core.coords, expected),
                    places=9,
                )

    def test_orange_diagonal_only_while_exactly_default(self):
        dialog = self.dialog()
        for view in dialog.slice_views.values():
            self.assertIsNotNone(view._diagonal)

        dialog.ratio_spins["E"].setValue(1.5)
        self.app.processEvents()
        for view in dialog.slice_views.values():
            self.assertIsNone(view._diagonal)

        dialog.reset_button.click()
        self.app.processEvents()
        self.assertTrue(dialog.ratio().is_default())
        for view in dialog.slice_views.values():
            self.assertIsNotNone(view._diagonal)

    def test_near_default_values_snap_back(self):
        dialog = self.dialog()
        dialog.ratio_spins["X"].setValue(1.005)
        self.app.processEvents()
        self.assertTrue(dialog.ratio().is_default())

    def test_stretch_request_multiplies_the_dragged_axis(self):
        dialog = self.dialog()
        dialog._on_stretch("X", 2.0)
        self.assertAlmostEqual(dialog.ratio().x, 2.0)
        self.assertAlmostEqual(dialog.ratio().y, 1.0)
        self.assertAlmostEqual(dialog.ratio().e, 1.0)

    def test_preview_sliders_do_not_commit_a_ratio(self):
        dialog = self.dialog()
        committed = []
        dialog.ratioCommitted.connect(committed.append)
        slider = dialog.sliders["XY"]
        slider.setValue(1)
        self.app.processEvents()
        self.assertEqual(committed, [])
        self.assertTrue(dialog.ratio().is_default())

    def test_scan_slider_only_changes_the_preview_frame(self):
        dialog = self.dialog()
        self.assertIsNotNone(dialog.scan_slider)
        dialog.scan_slider.setValue(2)
        self.app.processEvents()
        self.assertEqual(dialog._scan_index, 2)
        self.assertTrue(dialog.ratio().is_default())

    def test_accept_emits_the_ratio_once(self):
        dialog = self.dialog()
        committed = []
        dialog.ratioCommitted.connect(committed.append)
        dialog.ratio_spins["Y"].setValue(0.5)
        dialog.accept()
        self.assertEqual(len(committed), 1)
        self.assertAlmostEqual(committed[0].y, 0.5)


if __name__ == "__main__":
    unittest.main()
