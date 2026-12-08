"""绘制比例的会话状态：换源独立、重设轴后倍率保留、旋转可用条件。"""
import os
import tempfile
import unittest

import numpy as np

from bandscope.app.source_workspace import SourceWorkspaceMixin
from bandscope.core import drawing_ratio as ratio_model
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.source_session import SourceSession


def _write_npz(directory, name, *, physical_axes):
    raw = np.linspace(0.0, 1.0, num=6 * 5 * 4, dtype=np.float32).reshape(6, 5, 4)
    payload = {"sample": raw, "axis_order": np.asarray(["X", "Y", "E"])}
    if physical_axes:
        payload.update(
            kx=np.linspace(-1.0, 1.0, 6),
            ky=np.linspace(-2.0, 2.0, 5),
            kx_unit=np.asarray(["Å⁻¹"]),
            ky_unit=np.asarray(["Å⁻¹"]),
        )
    path = os.path.join(directory, name)
    np.savez(path, **payload)
    return path


class _Manager:
    def __init__(self, session):
        self._session = session

    def active(self):
        return self._session


class _Host(SourceWorkspaceMixin):
    """只挂绘制比例需要的窗口状态；刷新入口记录调用而不真的重绘。"""

    def __init__(self, core, session):
        self.core = core
        self.source_manager = _Manager(session)
        self.refreshes = []

    def request_refresh(self, cause, quality=None, **kwargs):
        self.refreshes.append((cause, quality))


class DrawingRatioSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def core(self, *, physical_axes=True, name="source.npz"):
        core = AnalyzerCore()
        success, info = core.load_npz(_write_npz(self.temp.name, name, physical_axes=physical_axes))
        self.assertTrue(success, info)
        return core

    def session(self):
        return SourceSession(
            session_id="s1", entry_kind="npz", entry_path="a", primary_path="a",
            alias="a", alias_base="a",
        )

    def test_session_starts_at_the_default_ratio(self):
        host = _Host(self.core(), self.session())
        self.assertTrue(host._active_drawing_ratio().is_default())
        self.assertEqual(host._drawing_lengths(), host._drawing_default().lengths)

    def test_committing_a_ratio_writes_the_session_and_refreshes(self):
        session = self.session()
        host = _Host(self.core(), session)
        self.assertTrue(host.on_drawing_ratio_changed(ratio_model.DrawingRatio(x=2.0)))
        self.assertAlmostEqual(session.drawing_ratio.x, 2.0)
        self.assertEqual(len(host.refreshes), 1)

    def test_invalid_ratio_is_rejected_and_keeps_the_previous_value(self):
        session = self.session()
        host = _Host(self.core(), session)
        host.on_drawing_ratio_changed(ratio_model.DrawingRatio(x=1.5))
        self.assertFalse(host.on_drawing_ratio_changed({"x": -1.0}))
        self.assertAlmostEqual(session.drawing_ratio.x, 1.5)
        self.assertEqual(len(host.refreshes), 1)

    def test_each_source_keeps_its_own_ratio(self):
        first = self.session()
        host = _Host(self.core(name="first.npz"), first)
        host.on_drawing_ratio_changed(ratio_model.DrawingRatio(e=3.0))
        second = SourceSession(
            session_id="s2", entry_kind="npz", entry_path="b", primary_path="b",
            alias="b", alias_base="b",
        )
        host.source_manager = _Manager(second)
        self.assertTrue(host._active_drawing_ratio().is_default())
        host.source_manager = _Manager(first)
        self.assertAlmostEqual(host._active_drawing_ratio().e, 3.0)

    def test_ratio_multiplier_survives_a_different_default(self):
        """换一份单位不同数据源：默认长度重算，倍率保留。"""

        host = _Host(self.core(physical_axes=True), self.session())
        host.on_drawing_ratio_changed(ratio_model.DrawingRatio(x=2.0))
        physical_lengths = host._drawing_lengths()

        host.core = self.core(physical_axes=False, name="index.npz")
        index_lengths = host._drawing_lengths()
        self.assertNotEqual(physical_lengths, index_lengths)
        self.assertAlmostEqual(host._active_drawing_ratio().x, 2.0)
        self.assertAlmostEqual(index_lengths[0], 2.0 * host._drawing_default().lengths[0])

    def test_rotation_is_blocked_when_x_and_y_are_stretched_apart(self):
        host = _Host(self.core(physical_axes=True), self.session())
        self.assertTrue(host._rotation_allowed())

        host.on_drawing_ratio_changed(ratio_model.DrawingRatio(x=2.0))
        self.assertFalse(host._rotation_allowed())

        host.on_drawing_ratio_changed(ratio_model.DrawingRatio())
        self.assertTrue(host._rotation_allowed())

    def test_rotation_stays_available_without_units(self):
        """无单位数据保持可旋转（既有行为）；只有单位不同或手动拉伸不等才禁用。"""

        host = _Host(self.core(physical_axes=False, name="index.npz"), self.session())
        self.assertTrue(host._rotation_allowed())

    def test_rotation_is_blocked_when_units_differ(self):
        core = self.core(physical_axes=True, name="mixed.npz")
        core.coord_units["Y"] = "deg"
        host = _Host(core, self.session())
        self.assertFalse(host._rotation_allowed())

    def test_spacing_follows_the_ratio(self):
        host = _Host(self.core(), self.session())
        shape = (6, 5, 4)
        default_spacing = host._drawing_spacing(shape)
        host.on_drawing_ratio_changed(ratio_model.DrawingRatio(x=2.0))
        stretched = host._drawing_spacing(shape)
        self.assertAlmostEqual(stretched[0], 2.0 * default_spacing[0])
        self.assertAlmostEqual(stretched[1], default_spacing[1])


if __name__ == "__main__":
    unittest.main()
