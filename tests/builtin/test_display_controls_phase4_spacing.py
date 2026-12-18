# -*- coding: utf-8 -*-
"""G3-033：3D 显示通道 spacing 与 opacity_unit_distance 同源（绘制比例 / 裁剪 / 旋转）。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_PAGE_TYPES,
)
from bandscope.core.display_style import new_display_style
from bandscope.core.drawing_ratio import (
    DrawingRatio,
    legacy_full_spacing,
    world_lengths,
    world_spacing,
)
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.processing.display_transfer import (
    opacity_reference_distance,
    volume_unit_distance,
)
from tests.builtin.test_canvas_helpers import ensure_app
from tests.integration._v2_slice_support import write_synthetic_4d


class DisplayControlsSpacingPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-spacing-p4-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        self._tmp.cleanup()

    def boot(self):
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "spacing_source.npz", shape=(4, 3, 5, 4))
        load = self.data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(load.ok, load.message)
        self.source_id = load.source_id
        self.fixture = fixture
        self.home_provider = next(
            provider
            for provider in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(provider, "page_kind", "") == "builtin:home"
        )
        return self.workspace, self.data, self.canvas

    def _make_home(self, params):
        receipt = self.workspace.create_page(
            "builtin:home",
            source_id=self.source_id,
            params=dict(params),
            title="主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return self.workspace.get_page(receipt.page_id), receipt

    def _render_model(self, page, data_service=None):
        page = self.workspace.get_page(page.page_id)
        return self.home_provider.compute_render_model(
            page, self.data if data_service is None else data_service, None
        )

    def _ratio_spacing(self):
        default_ratio = self.data.default_drawing_ratio(self.source_id)
        ratio = self.data.drawing_ratio(self.source_id)
        full_shape = tuple(int(size) for size in self.fixture["shape"][:3])
        return tuple(
            float(v) for v in world_spacing(full_shape, world_lengths(ratio, default_ratio.lengths))
        )

    def _expected_unit_distance(self, fields, spacing):
        if fields.get("independent"):
            return opacity_reference_distance(fields["geometry_context"]["full_shape"], spacing)
        return volume_unit_distance(tuple(np.asarray(fields["color"]).shape), spacing)

    def _canvas_service(self):
        instance = self.runtime.active_instance("builtin.canvas")
        self.assertIsNotNone(instance)
        return instance.plugin._service

    def _canvas_proxy(self):
        return self._canvas_service()._data_service()

    def _surface_render_spacing(self, view_id, snapshot):
        service = self._canvas_service()
        attached = service._attached(view_id)
        surface = getattr(attached, "surface", None)
        self.assertIsNotNone(surface)
        shape = tuple(int(value) for value in np.asarray(snapshot.array).shape)
        context = surface._render_context_for(shape)
        spacing = context.get("spacing")
        self.assertIsNotNone(spacing)
        return tuple(float(value) for value in spacing)

    def _assert_fields_use_spacing(self, fields, spacing):
        stored = fields["geometry_context"].get("spacing")
        self.assertIsNotNone(stored)
        np.testing.assert_allclose(
            [float(v) for v in stored], [float(v) for v in spacing], rtol=0, atol=1e-12
        )
        expected = self._expected_unit_distance(fields, spacing)
        self.assertAlmostEqual(
            float(fields["opacity_unit_distance"]), float(expected), places=9
        )

    # ------------------------------------------------------------------ G3-033
    def test_spacing_and_opacity_unit_distance_match_under_drawing_ratio_crop_and_rotation(self):
        _workspace, data, _canvas = self.boot()
        receipt = data.set_drawing_ratio(
            self.source_id, DrawingRatio(x=2.0, y=1.0, e=0.5)
        )
        self.assertTrue(receipt.ok, receipt.message)
        ratio_spacing = self._ratio_spacing()
        raw_shape = tuple(int(size) for size in self.fixture["shape"][:3])
        legacy_spacing = tuple(float(v) for v in legacy_full_spacing(raw_shape))
        self.assertFalse(np.allclose(ratio_spacing, legacy_spacing))
        proxy = self._canvas_proxy()

        # 1) 非默认绘制比例：直接取绘制比例来源。
        page, page_receipt = self._make_home(
            {"frame_index": 0, "display_style": new_display_style()}
        )
        snapshot = self._render_model(page)
        fields = snapshot.metadata["enhancement"]
        unrotated_alpha = np.asarray(fields["alpha"]).copy()
        self._assert_fields_use_spacing(fields, ratio_spacing)
        self.assertFalse(
            np.isclose(
                fields["opacity_unit_distance"],
                self._expected_unit_distance(fields, legacy_spacing),
            )
        )
        # 生产路径经画布代理取数：契约已授权 drawing_ratio（集成任务第 4 阶段补入 IDataService）后，
        # 代理路径与直接路径必须同源，不再回退 legacy spacing。
        proxy_snapshot = self._render_model(page, proxy)
        proxy_fields = proxy_snapshot.metadata["enhancement"]
        surface_spacing = self._surface_render_spacing(page_receipt.view_id, proxy_snapshot)
        self._assert_fields_use_spacing(proxy_fields, surface_spacing)
        np.testing.assert_allclose(
            [float(v) for v in surface_spacing],
            [float(v) for v in ratio_spacing],
            rtol=0,
            atol=1e-12,
        )

        # 2) 裁剪：spacing 与渲染同源，颜色/透明通道与裁剪后的数据同域。
        crop = {
            "view": "3d",
            "axes": ["X", "Y", "E"],
            "bounds": [-0.2, 0.2, -2.5, 2.5, -2.0, 2.0],
            "operation": "crop",
        }
        update = self.workspace.update_page_params(
            page.page_id, {"crop_regions": [crop]}, recompute=False
        )
        self.assertTrue(update.ok, update.message)
        cropped = self._render_model(page)
        cropped_fields = cropped.metadata["enhancement"]
        self.assertLess(int(cropped.array.shape[0]), int(raw_shape[0]))
        self.assertEqual(tuple(cropped_fields["alpha"].shape), tuple(cropped.array.shape))
        self.assertEqual(tuple(cropped_fields["color"].shape), tuple(cropped.array.shape))
        self._assert_fields_use_spacing(cropped_fields, ratio_spacing)
        cropped_proxy = self._render_model(page, proxy)
        cropped_proxy_fields = cropped_proxy.metadata["enhancement"]
        cropped_surface_spacing = self._surface_render_spacing(
            page_receipt.view_id, cropped_proxy
        )
        self._assert_fields_use_spacing(cropped_proxy_fields, cropped_surface_spacing)
        self.assertEqual(tuple(cropped_proxy_fields["alpha"].shape), tuple(cropped_proxy.array.shape))

        # 3) 旋转：spacing 不变，通道与旋转后的体同形状同源。
        rotated_page, rotated_receipt = self._make_home(
            {"frame_index": 0, "display_style": new_display_style(), "rotation_deg": 30.0}
        )
        rotated = self._render_model(rotated_page)
        rotated_fields = rotated.metadata["enhancement"]
        self.assertTrue(rotated.metadata.get("rotation_applied"))
        self.assertEqual(tuple(rotated_fields["alpha"].shape), tuple(rotated.array.shape))
        self.assertEqual(tuple(rotated_fields["color"].shape), tuple(rotated.array.shape))
        self.assertEqual(float(rotated_fields["geometry_context"]["rotation_angle"]), 30.0)
        self._assert_fields_use_spacing(rotated_fields, ratio_spacing)
        rotated_proxy = self._render_model(rotated_page, proxy)
        rotated_proxy_fields = rotated_proxy.metadata["enhancement"]
        rotated_surface_spacing = self._surface_render_spacing(
            rotated_receipt.view_id, rotated_proxy
        )
        self._assert_fields_use_spacing(rotated_proxy_fields, rotated_surface_spacing)
        self.assertFalse(
            np.array_equal(np.asarray(rotated_fields["alpha"]), unrotated_alpha)
        )

    def test_rotated_single_planes_match_time_integrated_volume(self):
        from scipy.ndimage import rotate

        self.boot()
        volume = self.fixture["data"][..., 1:3].sum(axis=3, dtype=np.float32)
        rotated = rotate(volume, -27, reshape=False, order=1)
        for axis, role in enumerate(("X", "Y", "E")):
            with self.subTest(role=role):
                page, _ = self._make_home({
                    "time_range": [1, 2], "slice_axis": role, "slice_index": 1,
                    "rotation_deg": -27.0,
                })
                snap = self._render_model(page)
                self.assertTrue(snap.metadata["rotation_applied"])
                np.testing.assert_allclose(snap.array, rotated.take(1, axis=axis).T,
                                           atol=1e-5, rtol=1e-5)

    def test_background_lock_from_state_is_honored_by_home_render_metadata(self):
        _workspace, _data, _canvas = self.boot()
        style = new_display_style()
        state = {
            "background": copy.deepcopy(style),
            "regions": [],
            "revision": 1,
            "background_locked_range": (5.0, 50.0),
        }
        page, _receipt = self._make_home(
            {
                "frame_index": 0,
                "display_style": style,
                "local_enhancement": state,
            }
        )
        snapshot = self._render_model(page)
        fields = snapshot.metadata["enhancement"]
        self.assertIsNotNone(fields)
        self.assertEqual(tuple(fields["background_range"]), (5.0, 50.0))
        self.assertEqual(float(fields["background_level_info"]["data_min"]), 5.0)
        self.assertEqual(float(fields["background_level_info"]["data_max"]), 50.0)


if __name__ == "__main__":
    unittest.main()
