# -*- coding: utf-8 -*-
"""曲线页缩放 / 平移纯逻辑（bandscope.core.curve_zoom）的单测。"""
import random
import unittest

from bandscope.core.curve_zoom import (
    MAX_EFFECTIVE,
    MAX_REQUESTED,
    CurveZoomState,
    ratio_from_requested,
    requested_from_ratio,
    wheel_factor,
)


def _state(baseline=(0.0, 10.0, -1.0, 1.0)):
    state = CurveZoomState()
    assert state.capture_baseline(*baseline, new_page=True)
    return state


def _assert_window(case, state, expected):
    """逐元素比较窗口（浮点容差），并保持轴向。"""
    window = state.window()
    case.assertEqual(len(window), 4)
    for actual, target in zip(window, expected):
        case.assertAlmostEqual(actual, target, places=9)


class WheelFactorTests(unittest.TestCase):
    def test_positive_steps_zoom_in_and_invalid_input_is_neutral(self):
        self.assertGreater(wheel_factor(1.0), 1.0)
        self.assertLess(wheel_factor(-1.0), 1.0)
        self.assertAlmostEqual(wheel_factor(2.0), wheel_factor(1.0) ** 2)
        self.assertAlmostEqual(wheel_factor(0.5), wheel_factor(1.0) ** 0.5)
        for bad in (0, None, "", float("nan"), float("inf"), "x"):
            self.assertEqual(wheel_factor(bad), 1.0, bad)


class BaselineTests(unittest.TestCase):
    def test_unavailable_until_baseline_is_captured(self):
        state = CurveZoomState()
        self.assertFalse(state.available)
        self.assertIsNone(state.window())
        self.assertIsNone(state.baseline)
        self.assertFalse(state.wheel(2.0, 1.0, 1.0))
        self.assertFalse(state.pan(1.0, 1.0))
        self.assertFalse(state.set_ratio(2.0, 2.0))
        self.assertFalse(state.reset_view())
        self.assertTrue(state.at_baseline())

    def test_degenerate_or_non_finite_baseline_is_rejected(self):
        state = CurveZoomState()
        self.assertFalse(state.capture_baseline(0.0, 0.0, 0.0, 1.0))
        self.assertFalse(state.capture_baseline(0.0, 1.0, float("nan"), 1.0))
        self.assertFalse(state.capture_baseline("a", 1.0, 0.0, 1.0))
        self.assertFalse(state.available)

    def test_snapshot_reports_requested_effective_baseline_and_window(self):
        state = _state()
        snapshot = state.snapshot()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["requested"], [1.0, 1.0])
        self.assertEqual(snapshot["effective"], [1.0, 1.0])
        self.assertEqual(snapshot["baseline"], [0.0, 10.0, -1.0, 1.0])
        self.assertEqual(snapshot["window"], [0.0, 10.0, -1.0, 1.0])


class WheelTests(unittest.TestCase):
    def test_wheel_zooms_about_cursor(self):
        state = _state()
        self.assertTrue(state.wheel(2.0, 2.0, 0.0))
        x0, x1, y0, y1 = state.window()
        self.assertAlmostEqual(x1 - x0, 5.0)
        self.assertAlmostEqual(y1 - y0, 1.0)
        # 锚点保持同一相对位置。
        self.assertAlmostEqual((2.0 - x0) / (x1 - x0), 0.2)
        self.assertAlmostEqual((0.0 - y0) / (y1 - y0), 0.5)
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertEqual(state.effective(), (2.0, 2.0))

    def test_wheel_without_anchor_uses_window_center(self):
        state = _state()
        self.assertTrue(state.wheel(2.0))
        x0, x1, y0, y1 = state.window()
        self.assertAlmostEqual((x0 + x1) / 2.0, 5.0)
        self.assertAlmostEqual((y0 + y1) / 2.0, 0.0)

    def test_anchor_outside_window_is_clamped(self):
        state = _state()
        state.wheel(2.0, 5.0, 0.0)
        # 锚点在窗口左侧之外：夹到窗口左边界。
        self.assertTrue(state.wheel(2.0, -100.0, 0.0))
        x0, x1, _y0, _y1 = state.window()
        self.assertAlmostEqual(x0, 2.5)
        self.assertAlmostEqual(x1 - x0, 2.5)

    def test_axes_touch_floor_independently(self):
        state = _state()
        self.assertTrue(state.set_ratio(1.0, 4.0))
        self.assertEqual(state.effective(), (1.0, 4.0))
        before = state.window()
        # 缩小：横轴已触底保持不动，纵轴继续缩小。
        self.assertTrue(state.wheel(0.5, 5.0, 0.0))
        x0, x1, y0, y1 = state.window()
        self.assertAlmostEqual((x0, x1), (before[0], before[1]))
        self.assertAlmostEqual(y1 - y0, 1.0)
        # 再次缩小：纵轴回到基线。
        self.assertTrue(state.wheel(0.5, 5.0, 0.0))
        self.assertAlmostEqual(state.window()[3] - state.window()[2], 2.0)
        self.assertEqual(state.effective(), (1.0, 1.0))
        # 两轴都触底后继续缩小不再变化，且不改写设定倍率。
        self.assertFalse(state.wheel(0.5, 5.0, 0.0))
        self.assertTrue(state.at_baseline())
        self.assertEqual(state.requested, (1.0, 4.0))
        # 从下限放大：横轴先动、纵轴随后。
        self.assertTrue(state.wheel(2.0, 5.0, 0.0))
        self.assertEqual(state.effective(), (1.0, 2.0))
        self.assertAlmostEqual(state.window()[1] - state.window()[0], 10.0)
        self.assertAlmostEqual(state.window()[3] - state.window()[2], 1.0)

    def test_floor_is_exactly_baseline_without_float_tail(self):
        for ratio in (1.0, 3.0, 7.0, 1.5, 1.0001):
            state = _state()
            state.set_ratio(ratio, ratio)
            for _ in range(80):
                state.wheel(0.5, 3.0, 0.2)
            self.assertTrue(state.at_baseline(), ratio)
            self.assertEqual(state.window(), (0.0, 10.0, -1.0, 1.0), ratio)
            self.assertEqual(state.effective(), (1.0, 1.0), ratio)
            self.assertEqual(state.requested, (ratio, ratio), ratio)

    def test_invalid_factor_is_noop(self):
        state = _state()
        for bad in (1.0, 0.0, -2.0, None, "x", float("nan"), float("inf")):
            self.assertFalse(state.wheel(bad, 1.0, 0.0), bad)
        self.assertTrue(state.at_baseline())

    def test_effective_ratio_is_capped(self):
        state = _state()
        for _ in range(200):
            state.wheel(2.0, 5.0, 0.0)
        ex, ey = state.effective()
        self.assertLessEqual(ex, MAX_EFFECTIVE)
        self.assertLessEqual(ey, MAX_EFFECTIVE)
        x0, x1, _y0, _y1 = state.window()
        self.assertGreater(x1 - x0, 0.0)

    def test_inverted_axes_are_supported(self):
        state = _state((10.0, 0.0, 1.0, -1.0))
        self.assertTrue(state.wheel(2.0, 8.0, 0.5))
        x0, x1, y0, y1 = state.window()
        self.assertAlmostEqual(x0, 9.0)
        self.assertAlmostEqual(x1, 4.0)
        # 锚点 y=0.5 在原窗口的 25% 处，缩放后仍在 25% 处。
        self.assertAlmostEqual(y0, 0.75)
        self.assertAlmostEqual(y1, -0.25)
        self.assertAlmostEqual((0.5 - y0) / (y1 - y0), 0.25)
        self.assertTrue(state.wheel(0.5, 8.0, 0.5))
        self.assertTrue(state.at_baseline())


class PanTests(unittest.TestCase):
    def test_pan_shifts_window_and_clamps_to_baseline(self):
        state = _state()
        state.wheel(2.0, 5.0, 0.0)
        _assert_window(self, state, (2.5, 7.5, -0.5, 0.5))
        self.assertTrue(state.pan(1.0, 0.1))
        _assert_window(self, state, (3.5, 8.5, -0.4, 0.6))
        # 贴边停住：窗口不越出基线，尺寸不变。
        self.assertTrue(state.pan(100.0, 0.0))
        _assert_window(self, state, (5.0, 10.0, -0.4, 0.6))
        self.assertFalse(state.pan(100.0, 0.0))
        self.assertTrue(state.pan(-100.0, -100.0))
        _assert_window(self, state, (0.0, 5.0, -1.0, 0.0))
        self.assertFalse(state.pan(-1.0, -1.0))
        # 平移不改写设定倍率，也不改变缩放。
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertEqual(state.effective(), (2.0, 2.0))

    def test_pan_at_baseline_does_nothing(self):
        state = _state()
        self.assertFalse(state.pan(1.0, 1.0))
        self.assertTrue(state.at_baseline())

    def test_invalid_pan_is_noop(self):
        state = _state()
        state.wheel(2.0, 5.0, 0.0)
        for bad in (None, "x", float("nan"), float("inf")):
            self.assertFalse(state.pan(bad, 0.0), bad)
            self.assertFalse(state.pan(0.0, bad), bad)
        _assert_window(self, state, (2.5, 7.5, -0.5, 0.5))


class RatioTests(unittest.TestCase):
    def test_set_ratio_keeps_center_and_stacks_on_wheel_scale(self):
        state = _state()
        state.wheel(2.0, 5.0, 0.0)
        scale = state.scale
        self.assertTrue(state.set_ratio(3.0, 1.0))
        self.assertEqual(state.requested, (3.0, 1.0))
        self.assertEqual(state.scale, scale)
        self.assertEqual(state.effective(), (6.0, 2.0))
        x0, x1, y0, y1 = state.window()
        self.assertAlmostEqual((x0 + x1) / 2.0, 5.0)
        self.assertAlmostEqual((y0 + y1) / 2.0, 0.0)
        self.assertAlmostEqual(x1 - x0, 10.0 / 6.0)
        self.assertAlmostEqual(y1 - y0, 2.0 / 2.0)

    def test_set_ratio_clamps_below_one_and_caps(self):
        state = _state()
        # 小于 1 的倍率夹到 1.0；与原值相同且窗口不变时报告「无变化」。
        self.assertFalse(state.set_ratio(0.2, -3.0))
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertFalse(state.set_ratio("x", None))
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertTrue(state.set_ratio(2.0, 0.5))
        self.assertEqual(state.requested, (2.0, 1.0))
        state.set_ratio(1.0e12, 2.0)
        self.assertEqual(state.requested, (MAX_REQUESTED, 2.0))
        self.assertLessEqual(state.effective()[0], MAX_EFFECTIVE)

    def test_set_ratio_clamps_window_into_baseline(self):
        state = _state()
        state.wheel(2.0, 9.0, 0.9)
        state.set_ratio(1.0, 1.0)
        self.assertEqual(state.requested, (1.0, 1.0))
        state.set_ratio(4.0, 4.0)
        x0, x1, y0, y1 = state.window()
        self.assertGreaterEqual(x0, 0.0)
        self.assertLessEqual(x1, 10.0)
        self.assertGreaterEqual(y0, -1.0)
        self.assertLessEqual(y1, 1.0)
        self.assertAlmostEqual(x1 - x0, 10.0 / 8.0)
        self.assertAlmostEqual(y1 - y0, 2.0 / 8.0)

    def test_unchanged_ratio_reports_no_change(self):
        state = _state()
        self.assertFalse(state.set_ratio(1.0, 1.0))
        self.assertTrue(state.set_ratio(2.0, 1.0))
        self.assertFalse(state.set_ratio(2.0, 1.0))


class ResetAndPageTests(unittest.TestCase):
    def test_reset_returns_to_baseline_but_keeps_requested(self):
        state = _state()
        state.set_ratio(3.0, 2.0)
        state.wheel(2.0, 5.0, 0.0)
        state.pan(1.0, 0.0)
        self.assertFalse(state.at_baseline())
        self.assertTrue(state.reset_view())
        self.assertTrue(state.at_baseline())
        self.assertEqual(state.window(), (0.0, 10.0, -1.0, 1.0))
        self.assertEqual(state.requested, (3.0, 2.0))
        self.assertEqual(state.effective(), (1.0, 1.0))
        self.assertFalse(state.reset_view())
        # 复位后滚轮从「两轴都触底」的下限爬升：倍率仍是设定值与滚轮缩放的乘积，
        # 横轴（设定 3×）先离开下限，纵轴（设定 2×）随后。
        self.assertTrue(state.wheel(2.0, 5.0, 0.0))
        self.assertAlmostEqual(state.effective()[0], 2.0)
        self.assertAlmostEqual(state.effective()[1], 4.0 / 3.0)
        self.assertEqual(state.requested, (3.0, 2.0))
        # 滚轮缩放再乘 3（2/3 -> 2）后，有效倍率正好是设定倍率 × 2。
        self.assertTrue(state.wheel(3.0, 5.0, 0.0))
        self.assertAlmostEqual(state.effective()[0], 6.0)
        self.assertAlmostEqual(state.effective()[1], 4.0)

    def test_new_page_resets_requested_and_scale(self):
        state = _state()
        state.set_ratio(3.0, 2.0)
        state.wheel(2.0, 5.0, 0.0)
        state.on_new_page()
        self.assertFalse(state.available)
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertTrue(state.capture_baseline(0.0, 4.0, 0.0, 8.0))
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertEqual(state.window(), (0.0, 4.0, 0.0, 8.0))
        state.set_ratio(2.0, 2.0)
        self.assertTrue(state.capture_baseline(0.0, 4.0, 0.0, 8.0, new_page=True))
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertEqual(state.effective(), (1.0, 1.0))

    def test_data_refresh_keeps_ratio_and_relative_window(self):
        state = _state()
        state.wheel(2.0, 2.0, 0.0)
        _assert_window(self, state, (1.0, 6.0, -0.5, 0.5))
        self.assertTrue(state.capture_baseline(0.0, 20.0, -2.0, 2.0))
        self.assertEqual(state.requested, (1.0, 1.0))
        self.assertEqual(state.effective(), (2.0, 2.0))
        _assert_window(self, state, (2.0, 12.0, -1.0, 1.0))
        # 刷新后触底仍然回到新基线。
        for _ in range(10):
            state.wheel(0.5, 2.0, 0.0)
        _assert_window(self, state, (0.0, 20.0, -2.0, 2.0))


class AxisRatioTests(unittest.TestCase):
    """「纵轴 ÷ 横轴」比例：较小轴固定 1×，只放大另一轴。"""

    def test_ratio_maps_to_requested_with_smaller_axis_pinned(self):
        self.assertEqual(requested_from_ratio(1.0), (1.0, 1.0))
        self.assertEqual(requested_from_ratio(4.0), (1.0, 4.0))
        self.assertEqual(requested_from_ratio(0.5), (2.0, 1.0))
        self.assertEqual(requested_from_ratio(1.0e12), (1.0, MAX_REQUESTED))
        self.assertEqual(requested_from_ratio(1.0e-12), (MAX_REQUESTED, 1.0))
        for bad in (0, -1, None, "", float("nan"), float("inf"), "x"):
            self.assertIsNone(requested_from_ratio(bad), bad)

    def test_ratio_from_requested_handles_bad_input(self):
        self.assertEqual(ratio_from_requested((1.0, 2.0)), 2.0)
        self.assertEqual(ratio_from_requested([2.0, 1.0]), 0.5)
        for bad in (None, (), (0.0, 1.0), (1.0, float("nan")), "x"):
            self.assertEqual(ratio_from_requested(bad), 1.0, bad)

    def test_state_aspect_ratio_round_trip(self):
        state = _state()
        self.assertEqual(state.aspect_ratio, 1.0)
        self.assertTrue(state.set_aspect_ratio(4.0))
        self.assertEqual(state.requested, (1.0, 4.0))
        self.assertAlmostEqual(state.aspect_ratio, 4.0)
        self.assertEqual(state.snapshot()["aspect_ratio"], 4.0)
        self.assertTrue(state.set_aspect_ratio(0.25))
        self.assertEqual(state.requested, (4.0, 1.0))
        self.assertAlmostEqual(state.aspect_ratio, 0.25)
        # 无效比例不改写设定倍率。
        self.assertFalse(state.set_aspect_ratio("x"))
        self.assertEqual(state.requested, (4.0, 1.0))
        # 较小轴始终固定 1×：两轴倍率都不小于 1，窗口不超出基线。
        self.assertGreaterEqual(min(state.requested), 1.0)
        x0, x1, y0, y1 = state.window()
        self.assertGreaterEqual(min(x0, x1), 0.0)
        self.assertLessEqual(max(x0, x1), 10.0)


class InvariantTests(unittest.TestCase):
    def test_window_never_leaves_baseline_under_random_operations(self):
        rng = random.Random(20261224)
        state = _state()
        for _ in range(4000):
            action = rng.randrange(4)
            if action == 0:
                state.wheel(rng.choice((0.5, 0.8, 1.25, 2.0)), rng.uniform(-20, 20), rng.uniform(-5, 5))
            elif action == 1:
                state.pan(rng.uniform(-30, 30), rng.uniform(-30, 30))
            elif action == 2:
                state.set_ratio(rng.uniform(0.1, 8.0), rng.uniform(0.1, 8.0))
            else:
                state.reset_view()
            x0, x1, y0, y1 = state.window()
            self.assertGreaterEqual(min(x0, x1), 0.0)
            self.assertLessEqual(max(x0, x1), 10.0)
            self.assertGreaterEqual(min(y0, y1), -1.0)
            self.assertLessEqual(max(y0, y1), 1.0)
            self.assertGreater(x1 - x0, 0.0)
            self.assertGreater(y1 - y0, 0.0)
            ex, ey = state.effective()
            self.assertGreaterEqual(ex, 1.0)
            self.assertGreaterEqual(ey, 1.0)
            self.assertLessEqual(ex, MAX_EFFECTIVE)
            self.assertLessEqual(ey, MAX_EFFECTIVE)
            self.assertGreaterEqual(state.requested[0], 1.0)
            self.assertGreaterEqual(state.requested[1], 1.0)

    def test_requested_is_only_written_by_set_ratio_and_new_page(self):
        state = _state()
        state.set_ratio(2.5, 1.5)
        for _ in range(50):
            state.wheel(0.5, 1.0, 0.0)
            state.pan(3.0, -2.0)
            state.reset_view()
            state.capture_baseline(0.0, 12.0, -3.0, 3.0)
        self.assertEqual(state.requested, (2.5, 1.5))


if __name__ == "__main__":
    unittest.main()
