# -*- coding: utf-8 -*-
"""逐体素揭示通道：粒子落位即点亮，真实体素按到达时间逐个淡入。

用真实的体渲染会话（离屏 plotter，不绘制像素）跑真实的 VolumeReveal 与
VolumeAlphaChannel：接线、缓冲区与恢复都是生产路径，只有 OpenGL 绘制不参与。
"""
import hashlib
import unittest

import numpy as np
import pyvista as pv
from vtkmodules.util.numpy_support import vtk_to_numpy

from matplotlib import colormaps

from bandscope.extensions.volume_intro import glide_factor, reveal_factor, smoothstep01
from bandscope.processing import display_transfer
from bandscope.rendering.render_core import (
    VolumeAlphaChannel,
    VolumeRenderSession,
    VolumeReveal,
)

SHAPE = (6, 5, 8)
LEVELS = (0, 50, 100)
WIDTH = 0.06


def synthetic_data(shape=SHAPE, seed=11):
    """强度从暗到亮都有：基线不透明度才有高有低。"""
    rng = np.random.default_rng(seed)
    return rng.random(shape).astype(np.float32)


class RevealTestCase(unittest.TestCase):
    def setUp(self):
        self.plotter = pv.Plotter(off_screen=True, window_size=(32, 32))
        self.addCleanup(self.plotter.close)
        self.data = synthetic_data()
        self.session = VolumeRenderSession(self.plotter)
        self.session.render(self.data, LEVELS, "linear", show_axes=False, render=False)

    def flat_intensity(self):
        return np.asarray(self.session.host_buffer).ravel(order="F")

    def expected_baseline(self, multiplier=None):
        """与 VolumeAlphaChannel.apply 同一套算法独立算出的基线不透明度。"""
        base = display_transfer.opacity_values(
            self.flat_intensity(), self.session.level_info, self.session.opac_mode
        )
        if multiplier is not None:
            plane = SHAPE[0] * SHAPE[1]
            gain = np.repeat(np.asarray(multiplier, dtype=np.float64), plane)
            base = np.clip(base * gain, 0.0, 1.0)
        return base

    def mapper_scalars(self):
        array = self.session.volume.mapper.GetInput().GetPointData().GetScalars()
        return vtk_to_numpy(array)

    def begin(self, order=None, arrival=None):
        reveal = VolumeReveal(self.session, width=WIDTH)
        baseline = reveal.begin()
        if order is None:
            order = np.flatnonzero(baseline > 0.02)
            arrival = np.linspace(0.1, 0.9, order.size).astype(np.float32)
        reveal.bind(order, arrival, baseline)
        return reveal, baseline


class LifecycleTests(RevealTestCase):
    def test_begin_hides_every_voxel_and_keeps_the_intensity(self):
        reveal = VolumeReveal(self.session, width=WIDTH)
        baseline = reveal.begin()
        np.testing.assert_allclose(baseline, self.expected_baseline(), rtol=1e-6, atol=1e-6)
        self.assertTrue(np.all(reveal.alpha() == 0.0))
        self.assertIs(self.session._reveal, reveal)
        # 二分量接线：mapper 指向揭示自己的网格，独立分量关闭。
        scalars = self.mapper_scalars()
        self.assertEqual(scalars.shape[1], 2)
        np.testing.assert_array_equal(scalars[:, 0], self.flat_intensity())
        self.assertEqual(self.session.volume.GetProperty().GetIndependentComponents(), 0)

    def test_finish_restores_the_single_component_wiring(self):
        reveal, _baseline = self.begin()
        reveal.advance(0.5)
        reveal.finish()
        self.assertFalse(reveal.active)
        self.assertIsNone(self.session._reveal)
        scalars = self.mapper_scalars()
        self.assertEqual(scalars.ndim, 1)
        np.testing.assert_array_equal(scalars, self.flat_intensity())
        prop = self.session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 1)
        # 摘掉二分量通道后不透明度折线必须换回「强度 → 不透明度」。
        self.assertGreater(prop.GetScalarOpacity().GetSize(), 2)

    def test_finish_is_idempotent_and_safe_after_a_scene_rebuild(self):
        reveal, _baseline = self.begin()
        reveal.advance(0.5)
        # 场景重建：会话换了一套体渲染 actor 与网格，揭示不能再动它们。
        self.session.render(
            synthetic_data(shape=(4, 4, 6)), LEVELS, "linear", show_axes=False, render=False
        )
        volume = self.session.volume
        reveal.finish()
        self.assertFalse(reveal.active)
        self.assertEqual(volume.GetProperty().GetIndependentComponents(), 1)
        reveal.finish()

    def test_advance_before_bind_and_after_finish_do_nothing(self):
        reveal = VolumeReveal(self.session, width=WIDTH)
        reveal.begin()
        reveal.advance(0.9)
        self.assertTrue(np.all(reveal.alpha() == 0.0))
        reveal.finish()
        reveal.advance(1.0)


class WindowTests(RevealTestCase):
    def test_single_voxel_fades_in_over_the_window(self):
        baseline = self.expected_baseline()
        index = int(np.argmax(baseline))
        reveal, _ = self.begin(order=np.array([index]), arrival=np.array([0.5]))
        samples = []
        for progress in np.linspace(0.40, 0.60, 81):
            reveal.advance(float(progress))
            samples.append((float(progress), float(reveal.alpha()[index])))
        before = [value for progress, value in samples if progress < 0.5 - 1e-9]
        inside = [value for progress, value in samples if 0.5 <= progress < 0.5 + WIDTH]
        after = [value for progress, value in samples if progress >= 0.5 + WIDTH]
        self.assertTrue(all(value == 0.0 for value in before))
        # 窗口内按 smoothstep 上升：起点为 0，终点等于基线，中点正好一半。
        self.assertGreater(len(inside), 5)
        self.assertLess(inside[0], 0.02 * baseline[index])
        self.assertEqual(inside, sorted(inside))
        self.assertTrue(all(value > 0.0 for value in inside[1:]))
        np.testing.assert_allclose(after, baseline[index], rtol=1e-6, atol=1e-6)
        midpoint = float(reveal_factor(0.5 + WIDTH / 2.0, 0.5, WIDTH))
        self.assertAlmostEqual(midpoint, 0.5, places=6)
        self.assertAlmostEqual(float(smoothstep01(0.5)), 0.5, places=12)

    def test_each_frame_only_rewrites_voxels_inside_the_window(self):
        reveal, baseline = self.begin()
        arrival = np.asarray(reveal._arrival)
        total = arrival.size
        self.assertGreater(total, 100)
        previous_edge = None
        progress = 0.0
        while progress < 0.99:
            progress = min(0.99, progress + 0.01)
            before = reveal.alpha()
            reveal.advance(progress)
            after = reveal.alpha()
            changed = np.flatnonzero(before != after)
            edge = progress - WIDTH
            low = -np.inf if previous_edge is None else previous_edge
            expected = np.flatnonzero((arrival > low) & (arrival <= progress))
            window = reveal._order[expected]
            # 改写只落在本帧窗口里，窗口里的值都等于「基线 × 当前点亮程度」。
            self.assertTrue(np.all(np.isin(changed, window)))
            np.testing.assert_allclose(
                after[window],
                baseline[window] * reveal_factor(progress, arrival[expected], WIDTH),
                rtol=1e-6,
                atol=1e-7,
            )
            outside = np.ones(after.size, dtype=bool)
            outside[window] = False
            np.testing.assert_array_equal(after[outside], before[outside])
            # 写入量只与帧间隔成正比：远小于体素总数。
            self.assertLess(window.size, total)
            previous_edge = edge
        # 进度 1 是唯一的例外：整条基线写回，包括没参与揭示的体素。
        reveal.advance(1.0)
        np.testing.assert_allclose(reveal.alpha(), baseline, rtol=1e-6, atol=1e-7)

    def test_voxels_outside_the_arrival_field_stay_dark_until_progress_one(self):
        reveal, baseline = self.begin()
        reveal.advance(0.9)
        alpha = reveal.alpha()
        unbound = np.ones(alpha.size, dtype=bool)
        unbound[reveal._order] = False
        self.assertGreater(int(unbound.sum()), 0)
        self.assertTrue(np.all(alpha[unbound] == 0.0))
        # 进度 1：完整基线写回。阈值以下、没参与揭示的体素也恢复成基线，否则最后
        # 一帧会比正常画面少一层由这些低不透明度体素累积出来的薄雾。
        reveal.advance(1.0)
        np.testing.assert_allclose(reveal.alpha(), baseline, rtol=1e-6, atol=1e-7)
        self.assertEqual(float(reveal.revealed_fraction), 1.0)
        # 进度不会倒退：之后再推进一次，画面不变。
        snapshot = reveal.alpha().copy()
        reveal.advance(0.95)
        np.testing.assert_array_equal(reveal.alpha(), snapshot)

    def test_progress_never_runs_backwards(self):
        reveal, _baseline = self.begin()
        reveal.advance(0.8)
        snapshot = reveal.alpha()
        reveal.advance(0.3)
        np.testing.assert_array_equal(reveal.alpha(), snapshot)

    def test_large_frame_gap_lights_everything_behind_the_window(self):
        reveal, baseline = self.begin()
        reveal.advance(0.2)
        reveal.advance(1.0)
        np.testing.assert_allclose(
            reveal.alpha()[reveal._order], baseline[reveal._order], rtol=1e-6, atol=1e-6
        )


class CoexistenceTests(RevealTestCase):
    def _with_flat_band(self, value=0.5):
        multiplier = np.full(SHAPE[2], value, dtype=np.float64)
        self.session.render(
            self.data, LEVELS, "linear", show_axes=False, render=False,
            opacity_multiplier=multiplier,
        )
        return multiplier

    def test_baseline_is_the_session_channel_and_finish_hands_it_back(self):
        multiplier = self._with_flat_band()
        channel = self.session.alpha_channel
        self.assertIsInstance(channel, VolumeAlphaChannel)
        reveal = VolumeReveal(self.session, width=WIDTH)
        baseline = reveal.begin()
        np.testing.assert_allclose(baseline, channel.buffer[:, 1], rtol=0, atol=0)
        np.testing.assert_allclose(
            baseline, self.expected_baseline(multiplier), rtol=1e-6, atol=1e-6
        )
        order = np.flatnonzero(baseline > 0.02)
        reveal.bind(order, np.full(order.size, 0.2, dtype=np.float32), baseline)
        reveal.advance(0.25)
        self.assertTrue(np.all(reveal.alpha()[order] > 0.0))
        reveal.finish()
        self.assertIs(self.session.volume.mapper.GetInput(), channel.grid_alpha)
        self.assertEqual(self.session.volume.GetProperty().GetIndependentComponents(), 0)

    def test_session_rerender_mid_reveal_refreshes_the_baseline(self):
        reveal, baseline = self.begin()
        reveal.advance(0.7)
        snapshot = reveal.alpha().copy()
        self.assertTrue(np.any(snapshot > 0.0))
        # 入场期间用户打开平带插件：会话重绘，揭示必须按新基线重写，而不是把
        # 已经点亮的体素留在旧基线上。
        multiplier = self._with_flat_band(0.25)
        refreshed = self.expected_baseline(multiplier)
        expected = refreshed[reveal._order] * reveal_factor(
            0.7, reveal._arrival, WIDTH
        ).astype(np.float32)
        np.testing.assert_allclose(reveal.alpha()[reveal._order], expected, rtol=1e-5, atol=1e-6)
        # 会话重绘把 mapper 切到了自己的通道上；揭示随后把接线夺回来。
        self.assertIs(self.session.volume.mapper.GetInput(), reveal._channel.grid_alpha)
        self.assertEqual(self.session.volume.GetProperty().GetIndependentComponents(), 0)

    def test_rerender_after_progress_one_keeps_the_full_baseline(self):
        reveal, _baseline = self.begin()
        reveal.advance(1.0)
        # 进度 1 之后会话又重绘（换了基线）：完整基线跟着换，不按到达场把阈值
        # 以下的体素重新写成 0。
        multiplier = self._with_flat_band(0.25)
        np.testing.assert_allclose(
            reveal.alpha(), self.expected_baseline(multiplier), rtol=1e-5, atol=1e-6
        )

    def test_finish_marks_the_session_channel_for_reupload(self):
        self._with_flat_band()
        channel = self.session.alpha_channel
        grid_time = channel.grid_alpha.GetMTime()
        array_time = channel.vtk_array.GetMTime()
        reveal = VolumeReveal(self.session, width=WIDTH)
        baseline = reveal.begin()
        order = np.flatnonzero(baseline > 0.02)
        reveal.bind(order, np.full(order.size, 0.2, dtype=np.float32), baseline)
        reveal.advance(0.25)
        reveal.finish()
        # 体渲染 mapper 只在输入比上次构建新时才重传体素纹理；会话通道比揭示通道旧，
        # 摘掉之后必须显式标记，否则显卡上会一直留着揭示通道的最后一帧。
        self.assertGreater(channel.grid_alpha.GetMTime(), grid_time)
        self.assertGreater(channel.vtk_array.GetMTime(), array_time)

    def test_intensity_and_source_data_are_never_modified(self):
        digest = hashlib.sha1(np.ascontiguousarray(self.session.level_data).tobytes()).hexdigest()
        reveal, _baseline = self.begin()
        reveal.advance(0.6)
        np.testing.assert_array_equal(self.mapper_scalars()[:, 0], self.flat_intensity())
        reveal.finish()
        np.testing.assert_array_equal(self.mapper_scalars(), self.flat_intensity())
        self.assertEqual(
            hashlib.sha1(np.ascontiguousarray(self.session.level_data).tobytes()).hexdigest(),
            digest,
        )


class MaskedRevealTests(RevealTestCase):
    """带掩码揭示（吸回）：只有隐藏子集从 0 点亮，其余体素全程保持基线。"""

    def _subset(self, count=20):
        baseline = self.expected_baseline()
        hidden = np.flatnonzero(baseline > 0.02)[:count]
        return baseline, hidden

    def _masked(self, hidden):
        reveal = VolumeReveal(self.session, width=WIDTH)
        baseline = reveal.begin(hidden=hidden)
        order = np.asarray(hidden, dtype=np.int64)
        arrival = np.linspace(0.2, 0.8, order.size).astype(np.float32)
        reveal.bind(order, arrival, baseline)
        return reveal, baseline, order, arrival

    def test_begin_hides_only_the_subset(self):
        baseline, hidden = self._subset()
        reveal = VolumeReveal(self.session, width=WIDTH)
        returned = reveal.begin(hidden=hidden)
        np.testing.assert_allclose(returned, baseline, rtol=1e-6, atol=1e-6)
        alpha = reveal.alpha()
        np.testing.assert_allclose(alpha[hidden], 0.0, rtol=0, atol=0)
        keep = np.ones(alpha.size, dtype=bool)
        keep[hidden] = False
        np.testing.assert_allclose(alpha[keep], baseline[keep], rtol=1e-6, atol=1e-6)
        np.testing.assert_array_equal(self.mapper_scalars()[:, 0], self.flat_intensity())
        reveal.finish()

    def test_advance_only_writes_the_subset_and_progress_one_restores_all(self):
        baseline, hidden = self._subset()
        reveal, _baseline, order, _arrival = self._masked(hidden)
        keep = np.ones(baseline.size, dtype=bool)
        keep[order] = False
        reveal.advance(0.5)
        alpha = reveal.alpha()
        np.testing.assert_allclose(alpha[keep], baseline[keep], rtol=1e-6, atol=1e-6)
        self.assertTrue(np.any(alpha[order] > 0.0))
        self.assertTrue(np.any(alpha[order] < baseline[order]))
        reveal.advance(1.0)
        np.testing.assert_allclose(reveal.alpha(), baseline, rtol=1e-6, atol=1e-7)

    def test_hidden_indices_are_normalized(self):
        baseline, hidden = self._subset(5)
        first = int(hidden[0])
        reveal = VolumeReveal(self.session, width=WIDTH)
        reveal.begin(hidden=np.array([first, first, -5, baseline.size + 10], dtype=np.int64))
        alpha = reveal.alpha()
        self.assertEqual(float(alpha[first]), 0.0)
        keep = np.ones(alpha.size, dtype=bool)
        keep[first] = False
        np.testing.assert_allclose(alpha[keep], baseline[keep], rtol=1e-6, atol=1e-6)
        reveal.finish()

    def test_session_rerender_keeps_the_subset_dark(self):
        _baseline, hidden = self._subset()
        reveal, _b, order, _arrival = self._masked(hidden)
        reveal.advance(0.0)
        multiplier = np.full(SHAPE[2], 0.25, dtype=np.float64)
        self.session.render(
            self.data, LEVELS, "linear", show_axes=False, render=False,
            opacity_multiplier=multiplier,
        )
        refreshed = self.expected_baseline(multiplier)
        alpha = reveal.alpha()
        keep = np.ones(alpha.size, dtype=bool)
        keep[order] = False
        np.testing.assert_allclose(alpha[keep], refreshed[keep], rtol=1e-5, atol=1e-6)
        np.testing.assert_allclose(alpha[order], 0.0, rtol=0, atol=1e-7)

    def test_finish_restores_the_wiring(self):
        _baseline, hidden = self._subset(10)
        reveal, _b, _order, _arrival = self._masked(hidden)
        reveal.advance(0.6)
        reveal.finish()
        self.assertFalse(reveal.active)
        self.assertIsNone(self.session._reveal)
        scalars = self.mapper_scalars()
        self.assertEqual(scalars.ndim, 1)
        np.testing.assert_array_equal(scalars, self.flat_intensity())
        self.assertEqual(self.session.volume.GetProperty().GetIndependentComponents(), 1)

class MorphRevealTests(RevealTestCase):
    """显示映射滑移：缓冲从上一页的显示数组插值到新页的显示数组。"""

    WINDOW = (0.0, 0.6)

    def _arrays(self, scale=1.0, shift=0.0):
        """一份显示数组：颜色坐标与 alpha 都随平铺下标变化。"""
        size = int(np.prod(SHAPE))
        index = np.linspace(0.0, 1.0, size, dtype=np.float32)
        arrays = np.empty((size, 2), dtype=np.float32)
        arrays[:, 0] = np.clip(index * scale + shift, 0.0, 1.0)
        arrays[:, 1] = np.clip(0.2 + 0.6 * index * scale, 0.0, 1.0)
        return arrays

    def _hidden(self, count=12):
        baseline = self.expected_baseline()
        return np.flatnonzero(baseline > 0.02)[:count]

    def _morph(self, hidden=None, window=WINDOW, zero_hidden=False):
        reveal = VolumeReveal(self.session, width=WIDTH)
        baseline = reveal.begin(hidden=hidden)
        outgoing = self._arrays(scale=1.0)
        incoming = self._arrays(scale=0.5, shift=0.1)
        if hidden is not None:
            if zero_hidden:
                outgoing[hidden] = 0.0
            order = np.asarray(hidden, dtype=np.int64)
            arrival = np.linspace(0.2, 0.8, order.size).astype(np.float32)
            reveal.bind(order, arrival, baseline)
        self.assertTrue(reveal.set_morph(outgoing, incoming, window=window))
        return reveal, outgoing, incoming

    def buffer(self, reveal):
        return np.array(reveal._channel.buffer, dtype=np.float32, copy=True)

    def test_frame_zero_equals_the_outgoing_arrays(self):
        reveal, outgoing, _incoming = self._morph()
        self.assertTrue(reveal.morph_active)
        self.assertEqual(reveal.morph_blend(), 0.0)
        np.testing.assert_allclose(self.buffer(reveal), outgoing, rtol=0, atol=1e-7)
        scalars = self.mapper_scalars()
        self.assertEqual(scalars.shape[1], 2)
        self.assertTrue(np.all(scalars[:, 0] >= 0.0) and np.all(scalars[:, 0] <= 1.0))

    def test_progress_one_equals_the_incoming_arrays_in_both_components(self):
        reveal, _outgoing, incoming = self._morph(hidden=self._hidden(), zero_hidden=True)
        reveal.advance(0.5)
        reveal.advance(1.0)
        np.testing.assert_allclose(self.buffer(reveal), incoming, rtol=0, atol=1e-7)
        self.assertEqual(reveal.morph_blend(), 1.0)

    def test_visible_voxels_interpolate_with_the_glide_factor(self):
        hidden = self._hidden()
        reveal, outgoing, incoming = self._morph(hidden=hidden, zero_hidden=True)
        keep = np.ones(outgoing.shape[0], dtype=bool)
        keep[hidden] = False
        for progress in (0.15, 0.3, 0.45):
            reveal.advance(progress)
            factor = glide_factor(progress, self.WINDOW)
            expected = outgoing[keep] + (incoming[keep] - outgoing[keep]) * factor
            np.testing.assert_allclose(
                self.buffer(reveal)[keep], expected, rtol=1e-6, atol=1e-6
            )
            self.assertAlmostEqual(reveal.morph_blend(), factor, places=9)

    def test_hidden_voxels_stay_zero_until_their_arrival(self):
        hidden = self._hidden()
        reveal, _outgoing, _incoming = self._morph(hidden=hidden, zero_hidden=True)
        arrival = np.asarray(reveal._arrival)
        for progress in (0.0, 0.2, 0.5, 0.8, 0.95):
            reveal.advance(progress)
            alpha = reveal.alpha()
            pending = hidden[arrival > progress]
            if pending.size:
                np.testing.assert_array_equal(alpha[pending], 0.0)

    def test_glide_runs_without_an_arrival_field(self):
        # 退场方向不绑定到达场：没有游标也要从上一页走到新页。
        reveal, outgoing, incoming = self._morph()
        self.assertIsNone(reveal._cursor)
        reveal.advance(0.3)
        factor = glide_factor(0.3, self.WINDOW)
        expected = outgoing + (incoming - outgoing) * factor
        np.testing.assert_allclose(self.buffer(reveal), expected, rtol=1e-6, atol=1e-6)
        reveal.advance(1.0)
        np.testing.assert_allclose(self.buffer(reveal), incoming, rtol=0, atol=1e-7)

    def test_window_clamps_at_both_ends(self):
        reveal, outgoing, incoming = self._morph(window=(0.2, 0.4))
        reveal.advance(0.1)
        np.testing.assert_allclose(self.buffer(reveal), outgoing, rtol=0, atol=1e-7)
        reveal.advance(0.5)
        np.testing.assert_allclose(self.buffer(reveal), incoming, rtol=0, atol=1e-7)

    def test_mismatched_or_non_finite_arrays_are_refused(self):
        reveal = VolumeReveal(self.session, width=WIDTH)
        reveal.begin()
        self.assertFalse(reveal.set_morph(self._arrays()[:-1], self._arrays()))
        broken = self._arrays()
        broken[0, 1] = np.nan
        self.assertFalse(reveal.set_morph(broken, self._arrays()))
        self.assertFalse(reveal.morph_active)
        self.assertEqual(reveal.morph_blend(), 0.0)

    def test_session_rerender_rebases_without_a_jump_and_keeps_display_space(self):
        reveal, _outgoing, _incoming = self._morph()
        reveal.advance(0.3)
        before = self.buffer(reveal)
        multiplier = np.full(SHAPE[2], 0.25, dtype=np.float64)
        self.session.render(
            self.data, LEVELS, "linear", show_axes=False, render=False,
            opacity_multiplier=multiplier,
        )
        after = self.buffer(reveal)
        # 重新定基的那一帧等于重绘之前的画面；颜色坐标仍在显示空间里。
        np.testing.assert_allclose(after, before, rtol=1e-6, atol=1e-6)
        self.assertTrue(np.all(after[:, 0] >= 0.0) and np.all(after[:, 0] <= 1.0))
        # 新的目标是会话重绘之后的显示数组。
        reveal.advance(1.0)
        np.testing.assert_allclose(
            self.buffer(reveal), self.session.export_display_arrays(), rtol=1e-6, atol=1e-6
        )

    def test_mapper_transfer_is_the_plain_palette_over_the_unit_range(self):
        reveal, _outgoing, _incoming = self._morph()
        prop = self.session.volume.GetProperty()
        function = prop.GetRGBTransferFunction()
        palette = colormaps.get_cmap("magma")
        for position in (0.0, 1.0):
            # 与 apply_volume_display 同一套做法：调色板按 8 位取样后写进传递函数。
            expected = np.asarray(palette(position, bytes=True), dtype=np.float64)[:3] / 255.0
            np.testing.assert_allclose(function.GetColor(position), expected, atol=1e-6)
        self.assertEqual(tuple(self.session.volume.mapper.scalar_range), (0.0, 1.0))
        self.assertEqual(prop.GetIndependentComponents(), 0)

    def test_colorbar_follows_the_glide(self):
        reveal = VolumeReveal(self.session, width=WIDTH)
        reveal.begin()
        info = dict(self.session.level_info)
        outgoing_info = dict(info, black_value=0.0, white_value=1.0, gray_value=0.5)
        incoming_info = dict(info, black_value=0.0, white_value=2.0, gray_value=1.0)
        self.assertTrue(reveal.set_morph(
            self._arrays(), self._arrays(scale=0.5), window=(0.0, 1.0),
            outgoing_level_info=outgoing_info, incoming_level_info=incoming_info,
        ))
        bar = self.session.plotter.scalar_bars["Intensity"]
        before = bar.GetLookupTable().GetMTime()
        reveal.advance(0.5)
        self.assertGreater(bar.GetLookupTable().GetMTime(), before)

    def test_finish_restores_the_single_component_wiring(self):
        reveal, _outgoing, _incoming = self._morph()
        reveal.advance(0.5)
        reveal.finish()
        self.assertFalse(reveal.active)
        self.assertFalse(reveal.morph_active)
        self.assertIsNone(self.session._reveal)
        scalars = self.mapper_scalars()
        self.assertEqual(scalars.ndim, 1)
        np.testing.assert_array_equal(scalars, self.flat_intensity())
        prop = self.session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 1)
        self.assertGreater(prop.GetScalarOpacity().GetSize(), 2)


class ExportDisplayArraysTests(RevealTestCase):
    """会话导出的显示数组：颜色坐标 + 最终 alpha，与二分量通道同构。"""

    def test_plain_path_materializes_color_coordinates_and_alpha(self):
        arrays = self.session.export_display_arrays()
        self.assertEqual(arrays.shape, (int(np.prod(SHAPE)), 2))
        color, alpha = display_transfer.channels(
            self.session.level_data, self.session.level_info, self.session.opac_mode
        )
        np.testing.assert_allclose(arrays[:, 0], np.asarray(color).ravel(order="F"), rtol=1e-6, atol=1e-6)
        np.testing.assert_allclose(arrays[:, 1], np.asarray(alpha).ravel(order="F"), rtol=1e-6, atol=1e-6)
        self.assertTrue(np.all(arrays[:, 0] >= 0.0) and np.all(arrays[:, 0] <= 1.0))

    def test_plugin_multiplier_is_included(self):
        multiplier = np.full(SHAPE[2], 0.25, dtype=np.float64)
        self.session.render(
            self.data, LEVELS, "linear", show_axes=False, render=False,
            opacity_multiplier=multiplier,
        )
        arrays = self.session.export_display_arrays()
        np.testing.assert_allclose(
            arrays[:, 1], self.expected_baseline(multiplier), rtol=1e-5, atol=1e-6
        )

    def test_missing_data_returns_none(self):
        session = VolumeRenderSession(self.plotter)
        self.assertIsNone(session.export_display_arrays())


if __name__ == "__main__":
    unittest.main()
