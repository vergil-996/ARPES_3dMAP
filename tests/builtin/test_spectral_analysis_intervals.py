# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 区间绑定与时间/轴区间重算验收。"""
from __future__ import annotations

import copy
import dataclasses
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import CORE_DATA, CORE_EXPORT, CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.interval_binding import INTERVAL_KIND_AXIS, INTERVAL_KIND_TIME
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_spectral_analysis_plugin import (
    box2d_from_indices,
    box3d_from_indices,
)
from tests.integration._v2_slice_support import write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def write_static_3d(path: Path) -> dict:
    shape = (4, 3, 5)
    data = (np.arange(np.prod(shape), dtype=np.float32).reshape(shape) / 7.0).astype(np.float32)
    kx = np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64)
    ky = np.array([-2.0, 0.0, 2.0], dtype=np.float64)
    energy = np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64)
    np.savez(
        str(path), sample=data, kx=kx, ky=ky, E=energy,
        axis_order=np.asarray(["X", "Y", "E"]),
        kx_unit=np.asarray(["Å⁻¹"]), ky_unit=np.asarray(["Å⁻¹"]), E_unit=np.asarray(["eV"]),
    )
    return {"path": path, "data": data}


def with_params(page, **updates):
    provenance = copy.deepcopy(dict(getattr(page, "provenance", None) or {}))
    params = dict(provenance.get("params") or {})
    for key, value in updates.items():
        if value is _REMOVE:
            params.pop(key, None)
        else:
            params[key] = copy.deepcopy(value)
    provenance["params"] = params
    return dataclasses.replace(page, provenance=provenance)


_REMOVE = object()


class SpectralIntervalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-spectral-interval-")
        self.tmp_root = Path(self._tmp.name)
        self.runtimes = []
        self._boot_count = 0

    def tearDown(self):
        for runtime in self.runtimes:
            try:
                runtime.shutdown()
            except Exception:
                pass
        self.runtimes = []
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self, *, load_fixture: bool = True, static: bool = False):
        self._boot_count += 1
        root = self.tmp_root / f"boot-{self._boot_count}"
        data_root = root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtimes.append(runtime)
        self.assertTrue(receipt.ok, receipt.to_dict())
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        shell = runtime.services.lookup(CORE_SHELL)
        plugin = runtime.active_instance("builtin.spectral_analysis").plugin
        context = {"runtime": runtime, "workspace": workspace, "data": data, "shell": shell, "plugin": plugin}
        if static:
            fixture = write_static_3d(root / "static.npz")
        elif load_fixture:
            fixture = write_synthetic_4d(root / "syn4d.npz", shape=(4, 3, 5, 4))
        else:
            fixture = None
        if fixture is not None:
            loaded = data.load_source(str(fixture["path"]), display_name="合成数据")
            self.assertTrue(loaded.ok, loaded.message)
            context["fixture"] = fixture
            context["source_id"] = loaded.source_id
            context["axes"] = data.list_axes(loaded.source_id)
        return context

    @staticmethod
    def make_home(env, params, *, title="主页", open_view=True, activate=True):
        receipt = env["workspace"].create_page(
            "builtin:home", source_id=env["source_id"], params=dict(params),
            title=title, open_view=open_view, activate=activate,
        )
        assert receipt.ok, receipt.message
        return env["workspace"].get_page(receipt.page_id), receipt.view_id

    @staticmethod
    def add_selection(env, view_id, selection):
        added = env["shell"].execute_command(
            "builtin.crop_selection:add_selection", view_id=view_id
        )
        assert added.ok and added.result.get("ok"), added
        selection_id = int(added.result["selection_id"])
        controller = env["runtime"].active_instance("builtin.crop_selection").plugin._manager.selection_controller
        assert controller.update_selection(selection_id, selection)
        return selection_id

    @staticmethod
    def interval_dict(space, low, up, *, locked=False):
        interval = AxisInterval(
            space.minimum, space.maximum, low=low, up=up, locked=locked, axis_key="delay"
        )
        return interval

    # ------------------------------------------------------------------ 绑定读取/写回
    def test_edc_time_binding_reads_frozen_source_and_writes_interval(self):
        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        from tests.integration._v2_slice_support import write_synthetic_4d
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        edc_receipt = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(edc_receipt.ok, edc_receipt.message)
        page = env["workspace"].get_page(edc_receipt.page_id)
        provider = env["plugin"].provider("builtin:edc_curve")
        axes = env["axes"]
        self.assertIn("T", [axis.role for axis in axes])
        self.assertIsNone(provider.interval_binding(page, axes[:3], kind=INTERVAL_KIND_TIME))
        binding = provider.interval_binding(page, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(binding)
        self.assertEqual(binding.kind, INTERVAL_KIND_TIME)
        self.assertEqual(binding.space.key, "delay")
        self.assertEqual(binding.space.unit, "fs")
        self.assertEqual(binding.space.source, "file")
        self.assertAlmostEqual(binding.interval.low, 0.0)
        self.assertAlmostEqual(binding.interval.up, 0.0)
        self.assertTrue(binding.interval.locked)
        self.assertTrue(binding.editable)
        new_interval = self.interval_dict(binding.space, 10.0, 60.0)
        written = binding.write(new_interval)
        self.assertEqual(set(written), {"time_interval"})
        self.assertEqual(written["time_interval"]["axis_key"], "delay")
        self.assertAlmostEqual(written["time_interval"]["low"], 10.0)
        self.assertAlmostEqual(written["time_interval"]["up"], 60.0)
        receipt = env["workspace"].update_page_params(page.page_id, written, recompute=True)
        self.assertTrue(receipt.ok, receipt.message)
        updated = env["workspace"].get_page(page.page_id)
        reread = provider.interval_binding(updated, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(reread)
        self.assertAlmostEqual(reread.interval.low, 10.0)
        self.assertAlmostEqual(reread.interval.up, 60.0)
        self.assertFalse(reread.interval.locked)
        self.assertTrue(reread.editable)
        # 轴区间协议不适用于该 1D 结果页
        self.assertIsNone(provider.interval_binding(page, axes, kind=INTERVAL_KIND_AXIS))

    # ------------------------------------------------------------------ editable 矩阵
    def test_editable_rules_match_legacy_recomputable_conditions(self):
        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        self.add_selection(env, view_id, box3d_from_indices(fixture, (2, 3), (0, 1), (0, 2)))
        comparison_receipt = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(comparison_receipt.ok, comparison_receipt.message)
        comparison_page = env["workspace"].get_page(comparison_receipt.page_id)
        self.assertEqual(comparison_page.page_kind, "builtin:curve_comparison_1d")
        axes = env["axes"]
        cmp_provider = env["plugin"].provider("builtin:curve_comparison_1d")
        cmp_binding = cmp_provider.interval_binding(comparison_page, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(cmp_binding)
        self.assertTrue(cmp_binding.editable)
        non_edc_cmp = with_params(comparison_page, comparison_kind="builtin:slice_dos")
        self.assertFalse(cmp_provider.interval_binding(non_edc_cmp, axes, kind=INTERVAL_KIND_TIME).editable)

        # 单曲线 EDC 页参数（从比较页保留的 EDC 字段构造）与不完整来源
        params = comparison_page.provenance["params"]
        single_params = {
            "base_curve": copy.deepcopy(params["base_curve"]),
            "edc_source": copy.deepcopy(params["edc_source"]),
            "curve_metadata": [copy.deepcopy(params["curve_metadata"][0])],
            "comparison_kind": "edc_curve",
        }
        edc_provider = env["plugin"].provider("builtin:edc_curve")
        page_like = with_params(comparison_page)
        page_like = dataclasses.replace(
            page_like, provenance={"params": single_params}
        )
        edc_binding = edc_provider.interval_binding(page_like, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(edc_binding)
        self.assertTrue(edc_binding.editable)
        broken = dict(single_params)
        broken.pop("edc_source")
        broken_page = dataclasses.replace(page_like, provenance={"params": broken})
        broken_binding = edc_provider.interval_binding(broken_page, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(broken_binding)
        self.assertFalse(broken_binding.editable)
        no_meta = dict(single_params, curve_metadata=[])
        no_meta_page = dataclasses.replace(page_like, provenance={"params": no_meta})
        self.assertFalse(edc_provider.interval_binding(no_meta_page, axes, kind=INTERVAL_KIND_TIME).editable)

        # 对数页：只有 EDC + log10 可重算
        log_receipt = env["plugin"].runtime.apply_log_curve(comparison_page.page_id, open_view=False, activate=False)
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_page = env["workspace"].get_page(log_receipt.page_id)
        self.assertIn("edc_source", log_page.provenance["params"])
        log_provider = env["plugin"].provider("builtin:log_curve")
        self.assertTrue(log_provider.interval_binding(log_page, axes, kind=INTERVAL_KIND_TIME).editable)
        self.assertFalse(
            log_provider.interval_binding(with_params(log_page, log_base="ln"), axes, kind=INTERVAL_KIND_TIME).editable
        )
        self.assertFalse(
            log_provider.interval_binding(with_params(log_page, comparison_kind="builtin:slice_dos"), axes, kind=INTERVAL_KIND_TIME).editable
        )

        # Energy-DOS：来源冻结参数齐全时可重算；缺失时不可重算
        edos_receipt = env["plugin"].runtime.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(edos_receipt.ok, edos_receipt.message)
        edos_page = env["workspace"].get_page(edos_receipt.page_id)
        edos_provider = env["plugin"].provider("builtin:energy_dos")
        self.assertTrue(edos_provider.interval_binding(edos_page, axes, kind=INTERVAL_KIND_TIME).editable)
        self.assertFalse(
            edos_provider.interval_binding(with_params(edos_page, source_params=_REMOVE), axes, kind=INTERVAL_KIND_TIME).editable
        )

        # Slice-DOS 不参与时间区间绑定
        sdos_receipt = env["plugin"].runtime.create_slice_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(sdos_receipt.ok, sdos_receipt.message)
        sdos_page = env["workspace"].get_page(sdos_receipt.page_id)
        self.assertIsNone(env["plugin"].provider("builtin:slice_dos").interval_binding(sdos_page, axes, kind=INTERVAL_KIND_TIME))

        # 通用结果页：只有携带可重算 EDC 来源的 generic_curve 可编辑
        generic_provider = env["plugin"].provider("builtin:generic_curve")
        plain_generic = dataclasses.replace(
            page_like,
            provenance={"params": {"base_curve": copy.deepcopy(single_params["base_curve"])}},
        )
        plain_binding = generic_provider.interval_binding(plain_generic, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(plain_binding)
        self.assertFalse(plain_binding.editable)
        edc_generic = dataclasses.replace(page_like, provenance={"params": copy.deepcopy(single_params)})
        edc_generic_binding = generic_provider.interval_binding(edc_generic, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(edc_generic_binding)
        self.assertTrue(edc_generic_binding.editable)
        curves_provider = env["plugin"].provider("builtin:generic_curves")
        self.assertFalse(curves_provider.interval_binding(page_like, axes, kind=INTERVAL_KIND_TIME).editable)
        map_provider = env["plugin"].provider("builtin:generic_map2d")
        map_binding = map_provider.interval_binding(page_like, axes, kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(map_binding)
        self.assertFalse(map_binding.editable)
        self.assertIsNone(map_provider.interval_binding(page_like, axes, kind=INTERVAL_KIND_AXIS))

    def test_static_source_and_second_derivative_axis_binding(self):
        static_env = self.boot(static=True)
        home, _view = self.make_home(static_env, {"frame_index": 0})
        edos = static_env["plugin"].runtime.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(edos.ok, edos.message)
        edos_page = static_env["workspace"].get_page(edos.page_id)
        self.assertNotIn("T", [axis.role for axis in static_env["axes"]])
        self.assertIsNone(
            static_env["plugin"].provider("builtin:energy_dos").interval_binding(
                edos_page, static_env["axes"], kind=INTERVAL_KIND_TIME
            )
        )

        env = self.boot()
        home2, _view2 = self.make_home(env, {"slice_axis": 1, "slice_index": 1}, open_view=False, activate=False)
        sd = env["plugin"].runtime.create_second_derivative(home2.page_id, open_view=False, activate=False)
        self.assertTrue(sd.ok, sd.message)
        sd_page = env["workspace"].get_page(sd.page_id)
        sd_provider = env["plugin"].provider("builtin:second_derivative")
        time_binding = sd_provider.interval_binding(sd_page, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(time_binding)
        self.assertTrue(time_binding.editable)
        axis_binding = sd_provider.interval_binding(sd_page, env["axes"], kind=INTERVAL_KIND_AXIS)
        self.assertIsNotNone(axis_binding)
        self.assertEqual(axis_binding.kind, INTERVAL_KIND_AXIS)
        self.assertEqual(axis_binding.space.key, "Y")
        self.assertTrue(axis_binding.editable)
        self.assertAlmostEqual(axis_binding.interval.low, 0.0)
        self.assertAlmostEqual(axis_binding.interval.up, 0.0)
        self.assertTrue(axis_binding.interval.locked)
        no_source = with_params(sd_page, source_params=_REMOVE)
        broken_time = sd_provider.interval_binding(no_source, env["axes"], kind=INTERVAL_KIND_TIME)
        # 历史页可读取冻结结果。缺少来源时拒绝假装已经切换时间。
        self.assertIsNotNone(broken_time)
        self.assertTrue(broken_time.editable)
        self.assertIsNotNone(sd_provider.compute_render_model(no_source, env["data"], None))
        invalid = with_params(no_source, **broken_time.write(self.interval_dict(broken_time.space, 10., 60.)))
        with self.assertRaisesRegex(ValueError, "来源参数"):
            sd_provider.compute_render_model(invalid, env["data"], None)
        self.assertIsNone(sd_provider.interval_binding(no_source, env["axes"], kind=INTERVAL_KIND_AXIS))

    # ------------------------------------------------------------------ 重算数值一致性
    def test_edc_time_recompute_matches_direct_creation(self):
        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        edc = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(edc.ok, edc.message)
        page = env["workspace"].get_page(edc.page_id)
        provider = env["plugin"].provider("builtin:edc_curve")
        axes = env["axes"]
        binding = provider.interval_binding(page, axes, kind=INTERVAL_KIND_TIME)
        interval = self.interval_dict(binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(page.page_id, binding.write(interval), recompute=True)
        updated = env["workspace"].get_page(page.page_id)
        recomputed = provider.compute_render_model(updated, env["data"], None)
        self.assertEqual(recomputed.kind.value, "1d")
        # 直接创建：把来源页时间选择设为同一区间后重新生成 EDC
        env["workspace"].update_page_params(
            home.page_id,
            {"frame_index": None, "time_range": [1, 3], "time_interval": interval.as_dict()},
            recompute=True,
        )
        direct = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(direct.ok, direct.message)
        direct_model = provider.compute_render_model(
            env["workspace"].get_page(direct.page_id), env["data"], None
        )
        np.testing.assert_allclose(recomputed.axes[0].values, direct_model.axes[0].values, rtol=0, atol=1e-9)
        np.testing.assert_allclose(recomputed.array, direct_model.array, rtol=0, atol=1e-6)
        # 导出/上下文同样取重算后的曲线
        context = env["plugin"].provider("builtin:edc_curve").compute_render_model(
            updated, env["data"], None
        )
        np.testing.assert_allclose(context.array, recomputed.array, rtol=0, atol=1e-6)

    def test_comparison_and_log_time_recompute_match_direct_creation(self):
        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        self.add_selection(env, view_id, box3d_from_indices(fixture, (2, 3), (0, 1), (0, 2)))
        comparison = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(comparison.ok, comparison.message)
        cmp_page = env["workspace"].get_page(comparison.page_id)
        self.assertEqual(cmp_page.page_kind, "builtin:curve_comparison_1d")
        axes = env["axes"]
        cmp_provider = env["plugin"].provider("builtin:curve_comparison_1d")
        binding = cmp_provider.interval_binding(cmp_page, axes, kind=INTERVAL_KIND_TIME)
        interval = self.interval_dict(binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(cmp_page.page_id, binding.write(interval), recompute=True)
        updated = env["workspace"].get_page(cmp_page.page_id)
        context = cmp_provider.compute_context(updated, env["data"], None)
        self.assertEqual(len(context["curves"]), 2)
        self.assertTrue(context.get("curve_metadata"))
        self.assertEqual(len(context["curve_metadata"][0]["index_bounds"]), 6)
        env["workspace"].update_page_params(
            home.page_id,
            {"frame_index": None, "time_range": [1, 3], "time_interval": interval.as_dict()},
            recompute=True,
        )
        direct = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(direct.ok, direct.message)
        direct_ctx = cmp_provider.compute_context(
            env["workspace"].get_page(direct.page_id), env["data"], None
        )
        self.assertEqual(len(direct_ctx["curves"]), 2)
        for curve, expected in zip(context["curves"], direct_ctx["curves"]):
            np.testing.assert_allclose(curve["y_data"], expected["y_data"], rtol=0, atol=1e-6)

    def test_log_curve_time_recompute_matches_log10_of_direct_edc(self):
        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        edc = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(edc.ok, edc.message)
        edc_page = env["workspace"].get_page(edc.page_id)
        log_receipt = env["plugin"].runtime.apply_log_curve(edc_page.page_id, open_view=False, activate=False)
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_page = env["workspace"].get_page(log_receipt.page_id)
        self.assertIn("edc_source", log_page.provenance["params"])
        axes = env["axes"]
        log_provider = env["plugin"].provider("builtin:log_curve")
        binding = log_provider.interval_binding(log_page, axes, kind=INTERVAL_KIND_TIME)
        self.assertTrue(binding.editable)
        interval = self.interval_dict(binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(log_page.page_id, binding.write(interval), recompute=True)
        updated = env["workspace"].get_page(log_page.page_id)
        context = log_provider.compute_context(updated, env["data"], None)
        env["workspace"].update_page_params(
            home.page_id,
            {"frame_index": None, "time_range": [1, 3], "time_interval": interval.as_dict()},
            recompute=True,
        )
        direct = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(direct.ok, direct.message)
        direct_model = env["plugin"].provider("builtin:edc_curve").compute_render_model(
            env["workspace"].get_page(direct.page_id), env["data"], None
        )
        expected = np.log10(np.where(direct_model.array > 0, direct_model.array, np.nan))
        np.testing.assert_allclose(context["y_data"], expected, rtol=0, atol=1e-9, equal_nan=True)

    def test_energy_dos_time_recompute_matches_direct_creation(self):
        env = self.boot()
        home, _view = self.make_home(env, {"frame_index": 0})
        edos = env["plugin"].runtime.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(edos.ok, edos.message)
        page = env["workspace"].get_page(edos.page_id)
        provider = env["plugin"].provider("builtin:energy_dos")
        binding = provider.interval_binding(page, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertTrue(binding.editable)
        interval = self.interval_dict(binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(page.page_id, binding.write(interval), recompute=True)
        updated = env["workspace"].get_page(page.page_id)
        recomputed = provider.compute_render_model(updated, env["data"], None)
        env["workspace"].update_page_params(
            home.page_id,
            {"frame_index": None, "time_range": [1, 3], "time_interval": interval.as_dict()},
            recompute=True,
        )
        direct = env["plugin"].runtime.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(direct.ok, direct.message)
        direct_model = provider.compute_render_model(
            env["workspace"].get_page(direct.page_id), env["data"], None
        )
        np.testing.assert_allclose(recomputed.axes[0].values, direct_model.axes[0].values, rtol=0, atol=1e-9)
        np.testing.assert_allclose(recomputed.array, direct_model.array, rtol=0, atol=1e-6)

    def test_generic_curve_with_edc_source_recomputes(self):
        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        edc = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(edc.ok, edc.message)
        edc_page = env["workspace"].get_page(edc.page_id)
        ep = copy.deepcopy(edc_page.provenance["params"])
        generic_params = {
            "base_curve": ep["base_curve"],
            "edc_source": ep["edc_source"],
            "curve_metadata": ep["curve_metadata"],
            "source_page_id": ep.get("source_page_id"),
        }
        receipt = env["workspace"].create_page(
            "builtin:generic_curve", source_id=env["source_id"], params=generic_params,
            title="通用曲线（EDC）", open_view=False, activate=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        page = env["workspace"].get_page(receipt.page_id)
        provider = env["plugin"].provider("builtin:generic_curve")
        binding = provider.interval_binding(page, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(binding)
        self.assertTrue(binding.editable)
        interval = self.interval_dict(binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(page.page_id, binding.write(interval), recompute=True)
        updated = env["workspace"].get_page(page.page_id)
        recomputed = provider.compute_render_model(updated, env["data"], None)
        env["workspace"].update_page_params(
            home.page_id,
            {"frame_index": None, "time_range": [1, 3], "time_interval": interval.as_dict()},
            recompute=True,
        )
        direct = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        direct_model = env["plugin"].provider("builtin:edc_curve").compute_render_model(
            env["workspace"].get_page(direct.page_id), env["data"], None
        )
        np.testing.assert_allclose(recomputed.array, direct_model.array, rtol=0, atol=1e-6)

    def _curved_source(self):
        """沿 X 锐化后仍有沿 E 的曲率；由阈值、帧和处理顺序都能区分结果。"""
        env = self.boot(load_fixture=False)
        grid = np.linspace(-1, 1, 7)
        energy = np.linspace(1, -1, 9)
        x, y, e, t = np.meshgrid(grid, grid, energy, np.arange(3), indexing="ij")
        amplitude = 0.35 + 0.05 * t - (0.08 + 0.02 * t) * e**2
        volume = 5 - 0.5 * amplitude * x**2 - 0.02 * y**2 - (0.6 + 0.1 * t) * e**2
        path = self.tmp_root / "curved.npz"
        np.savez(
            path, sample=volume.astype(np.float32), kx=grid, ky=grid, E=energy,
            time=np.array([0., 10., 20.]), axis_order=["X", "Y", "E", "T"],
            kx_unit=["Å⁻¹"], ky_unit=["Å⁻¹"], E_unit=["eV"], time_unit=["fs"],
            scan_type=["time"], scan_name=["Delay"],
        )
        receipt = env["data"].load_source(str(path), display_name="二阶导对照")
        self.assertTrue(receipt.ok, receipt.message)
        env["source_id"] = receipt.source_id
        env["axes"] = env["data"].list_axes(receipt.source_id)
        env["slicing"] = env["runtime"].active_instance("builtin.slicing").plugin.runtime
        env["sd"] = env["plugin"].provider("builtin:second_derivative")
        env["home"], _ = self.make_home(env, {"frame_index": 1})
        return env

    def _derive(self, env, source, **kw):
        receipt = env["plugin"].runtime.create_second_derivative(
            source.page_id, open_view=False, activate=False, **kw
        )
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(receipt.page_id)

    def _set_result_time(self, env, page, lo, hi):
        binding = env["sd"].interval_binding(page, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertTrue(binding.editable)
        update = binding.write(self.interval_dict(binding.space, lo, hi, locked=lo == hi))
        receipt = env["workspace"].update_page_params(page.page_id, update, recompute=True)
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(page.page_id)

    def test_frozen_volume_threshold_survives_repeated_derivative_and_time_change(self):
        env = self._curved_source()
        ws, data, slicing = env["workspace"], env["data"], env["slicing"]
        volume = self._derive(env, env["home"], derivative_axis="X", threshold=0.2)
        a = slicing.create_axis_slice((1,), source_page=volume)[0]
        update = env["plugin"].runtime.set_second_derivative_threshold(volume.page_id, 0.5)
        self.assertTrue(update.ok, update.message)
        b = slicing.create_axis_slice((1,), source_page=ws.get_page(volume.page_id))[0]
        for receipt, threshold in ((a, 0.2), (b, 0.5)):
            section = ws.get_page(receipt.page_id)
            params = section.provenance["params"]
            upstream = params["source_3d"]["volume_recipe"]
            self.assertNotIn("derivative_snapshot", upstream)
            self.assertEqual(upstream["threshold"], threshold)
            result = self._derive(env, section)
            count = params["up"] - params["low"] + 1
            for frame in (1, 2, 0):
                changed = self._set_result_time(env, result, frame * 10., frame * 10.)
                info = env["sd"].derivative_context(changed, data)
                expected = count * (0.16 + 0.04 * frame) if threshold == 0.2 else 0.
                np.testing.assert_allclose(info["data_xy"], expected, atol=0.001)
            # 时间积分发生在上游阈值之前，两帧之和将同时越过两档阈值。
            changed = self._set_result_time(env, result, 10., 20.)
            np.testing.assert_allclose(
                env["sd"].derivative_context(changed, data)["data_xy"], count * 0.44, atol=0.002
            )

    def test_path_derivative_independent_time_threshold_export_and_restore(self):
        env = self._curved_source()
        ws, data, slicing, sd = env["workspace"], env["data"], env["slicing"], env["sd"]
        xy = slicing.create_axis_slice((2,), source_page=env["home"])[0]
        path = slicing.generate_path_slice(
            source_page=ws.get_page(xy.page_id),
            nodes=[(0, 3, "Γ"), (3, 3, "K"), (3, 6, "M")],
        )
        self.assertTrue(path.ok, path.message)
        source = ws.get_page(path.page_id)
        result = self._derive(env, source)
        self.assertIsNone(sd.interval_binding(result, env["axes"], kind=INTERVAL_KIND_AXIS))
        time = sd.interval_binding(result, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertEqual(time.interval.to_indices(time.space.coords), (1, 1))
        snapshot = sd.compute_render_model(result, data, None)
        self.assertEqual([axis.role for axis in snapshot.axes], ["K", "E"])
        self.assertEqual(snapshot.axes[0].unit, "Å⁻¹")
        self.assertEqual(snapshot.metadata["x_axis_guides"], snapshot.metadata["path_node_k"])
        self.assertEqual([label for _, label in snapshot.metadata["x_axis_labels"]], ["Γ", "K", "M"])
        np.testing.assert_allclose(snapshot.array[:, -1], 1.4, atol=1e-4)
        nodes = copy.deepcopy(source.provenance["params"]["path_nodes"])
        nodes[-1].update(x=6, y=3, label="N")
        segments = copy.deepcopy(source.provenance["params"]["path_segments"])
        segments[0]["thickness"] = 2.0
        ws.update_page_params(path.page_id, {
            "path_nodes": nodes, "path_segments": segments, "frame_index": 0,
        })
        calibrated = data.apply_calibration(
            env["source_id"], x=np.linspace(-3, 3, 7), y=np.linspace(-3, 3, 7),
            e=np.linspace(2, -2, 9),
        )
        self.assertTrue(calibrated.ok, calibrated.message)
        result = self._set_result_time(env, result, 20., 20.)
        self.assertTrue(env["plugin"].runtime.set_second_derivative_threshold(result.page_id, 1.5).ok)
        result = ws.get_page(result.page_id)
        changed = sd.compute_render_model(result, data, None)
        np.testing.assert_allclose(changed.array[:, -1], 1.6, atol=1e-4)
        self.assertEqual(changed.metadata["x_axis_labels"], snapshot.metadata["x_axis_labels"])
        np.testing.assert_allclose(changed.axes[0].values, snapshot.axes[0].values)
        result = self._set_result_time(env, result, 10., 20.)
        saved = json.loads(json.dumps(sd.serialize_page(result)))
        restored = dataclasses.replace(result, provenance={"params": sd.deserialize_page(saved, 8)})
        integrated = sd.compute_render_model(restored, data, None)
        np.testing.assert_allclose(integrated.array[:, -1], 3., atol=1e-4)
        from bandscope.builtin.spectral_analysis.exporting import build_second_derivative_export_data

        _, _, payload = build_second_derivative_export_data(
            restored, sd.derivative_context(restored, data), data
        )
        self.assertNotIn("kx", payload)
        np.testing.assert_allclose(payload["k"], integrated.axes[0].values)
        np.testing.assert_allclose(payload["E"], integrated.axes[1].values)
        np.testing.assert_allclose(payload["sample"], integrated.array.T, atol=1e-5)
        np.testing.assert_array_equal(payload["source_t_indices"], [1, 2])
        np.testing.assert_allclose(integrated.axes[1].values, snapshot.axes[1].values)
        export = env["runtime"].services.lookup(CORE_EXPORT)
        public = export.capture_publication_snapshot(result.page_id)
        self.assertEqual(public.view, "path_slice")
        self.assertEqual(list(public.payload["node_names"]), ["Γ", "K", "M"])
        output = self.tmp_root / "path_result.npz"
        receipt = export.export_page(result.page_id, "npz", str(output))
        self.assertTrue(receipt.ok, receipt.message)
        with np.load(output) as file:
            for key in ("sample", "k", "E", "source_t_indices"):
                np.testing.assert_allclose(file[key], payload[key])
            self.assertEqual(file["derivative_axis"].tolist(), ["E"])
            self.assertAlmostEqual(file["threshold"].item(), 1.5)
            self.assertEqual(file["path_node_names"].tolist(), ["Γ", "K", "M"])
            np.testing.assert_allclose(file["path_node_k"], snapshot.metadata["path_node_k"])
            np.testing.assert_allclose(file["path_thickness"], [0., 0.])
        self.assertTrue(sd.export_payload(result, "png", data).data.startswith(b"\x89PNG"))
        self.assertTrue(sd.export_payload(result, "csv", data).text.startswith("k / E,"))

    def test_path_derivative_workspace_recipe_restores_upstream_and_time(self):
        env = self._curved_source()
        ws, slicing = env["workspace"], env["slicing"]
        volume = self._derive(env, env["home"], derivative_axis="X", threshold=0.2)
        xy = slicing.create_axis_slice((2,), source_page=volume)[0]
        path = slicing.generate_path_slice(
            source_page=ws.get_page(xy.page_id), nodes=[(0, 3, "A"), (6, 3, "B")]
        )
        result = self._derive(env, ws.get_page(path.page_id))
        self.assertTrue(ws.activate_page(result.page_id).ok)
        recipe = self.tmp_root / "path.bsview.json"
        saved = env["runtime"].services.lookup(CORE_PERSISTENCE).save_recipe(str(recipe))
        self.assertTrue(saved.ok, saved.message)
        other = self.boot(load_fixture=False)
        loaded = other["runtime"].services.lookup(CORE_PERSISTENCE).load_recipe(
            str(recipe), relocate=lambda _: str(self.tmp_root / "curved.npz")
        )
        self.assertTrue(loaded.ok, loaded.message)
        restored = other["workspace"].active_page()
        self.assertEqual(restored.page_kind, "builtin:second_derivative")
        other["axes"] = other["data"].list_axes(restored.source_id)
        other["sd"] = other["plugin"].provider(restored.page_kind)
        updated = self._set_result_time(other, restored, 10., 20.)
        snapshot = other["sd"].compute_render_model(updated, other["data"], None)
        np.testing.assert_allclose(snapshot.array, 0.44, atol=0.001)

    def test_home_slice_derivative_maps_columns_and_energy_after_time_change(self):
        env = self._curved_source()
        for axis in (0, 1):
            page, _ = self.make_home(env, {"slice_axis": axis, "slice_index": 3, "frame_index": 1})
            result = self._derive(env, page, derivative_axis="X")
            self.assertEqual(result.provenance["params"]["derivative_axis"], "E")
            for frame, expected in ((None, 1.4), (20., 1.6)):
                child = result if frame is None else self._set_result_time(env, result, frame, frame)
                snapshot = env["sd"].compute_render_model(child, env["data"], None)
                self.assertEqual(snapshot.array.shape, (9, 7))
                self.assertEqual([a.role for a in snapshot.axes], ["Y" if axis == 0 else "X", "E"])
                np.testing.assert_allclose(snapshot.array[:, 3], expected, atol=0.001)

    def test_path_derivative_replays_rotated_cropped_thick_path_at_new_time(self):
        from bandscope.core.crop_model import CropSelection

        env = self._curved_source()
        ws, data, slicing = env["workspace"], env["data"], env["slicing"]
        xy = slicing.create_axis_slice((2,), source_page=env["home"])[0]
        ws.update_page_params(xy.page_id, {"rotation_deg": 18.0})
        path = slicing.generate_path_slice(
            source_page=ws.get_page(xy.page_id), nodes=[(1, 3, "A"), (5, 3, "B")], thickness=0.7,
        )
        provider = env["runtime"].active_instance("builtin.slicing").plugin.path_provider
        page = ws.get_page(path.page_id)
        initial = provider.compute_render_model(page, data, None)
        coords = initial.axes[0].values
        region = CropSelection("2d", ("K", "E"), (float(coords[1]), float(coords[-1]), -0.75, 0.75))
        ws.update_page_params(page.page_id, {"crop_regions": [region.to_dict()], "e_flipped": True})
        page = ws.get_page(page.page_id)
        result = self._derive(env, page)
        direct = with_params(page, frame_index=2)
        reference = provider.compute_render_model(direct, data, None)
        self.assertLess(reference.array.shape[0], initial.array.shape[0])
        self.assertLess(reference.array.shape[1], initial.array.shape[1])
        self.assertAlmostEqual(reference.metadata["path_segments"][0]["thickness"], 0.7)
        ws.update_page_params(page.page_id, {"crop_regions": [], "rotation_deg": 0., "e_flipped": False})
        changed = self._set_result_time(env, result, 20., 20.)
        computed = env["sd"].compute_render_model(changed, data, None)
        self.assertTrue(computed.e_flipped)
        self.assertTrue(computed.axes[1].is_flipped_display)
        for role, actual, expected in zip(("K", "E"), computed.axes, reference.axes):
            self.assertEqual(actual.role, role)
            np.testing.assert_allclose(actual.values, expected.values)
        from bandscope.builtin.spectral_analysis.common import compute_axis_second_derivative

        expected = compute_axis_second_derivative(
            reference.array, coordinate_axis=reference.axes[1].values, derivative_axis=0, threshold=0.
        )
        np.testing.assert_allclose(computed.array, expected, atol=1e-5)

    def test_volume_denoise_runs_after_first_derivative_exactly_once(self):
        import time
        from bandscope.processing import denoise_config as cfg
        from bandscope.builtin.spectral_analysis.common import compute_axis_second_derivative

        env = self._curved_source()
        ws, data, slicing = env["workspace"], env["data"], env["slicing"]
        volume = self._derive(env, env["home"], derivative_axis="X", threshold=0.2)
        pipeline = env["runtime"].services.lookup("builtin.denoise.pipeline")
        nodes = [{"id": "blur", "label": cfg.GAUSSIAN_METHOD_NAME,
                  "params": {"sigma_kx": 1.1, "sigma_ky": 0.8, "sigma_e": 1.2}}]
        pipeline.set_pipeline(nodes, page_id=volume.page_id)
        self.assertTrue(pipeline.apply_async(page_id=volume.page_id)["ok"])
        deadline = time.monotonic() + 5
        while pipeline.status(page_id=volume.page_id) not in ("applied", "error") and time.monotonic() < deadline:
            process_events(self.app, rounds=2)
            time.sleep(0.01)
        self.assertEqual(pipeline.status(page_id=volume.page_id), "applied")
        shown = env["sd"].compute_render_model(volume, data, None)
        section = slicing.create_axis_slice((1,), source_page=volume)[0]
        page = ws.get_page(section.page_id)
        params = page.provenance["params"]
        slab = shown.array[:, params["low"]:params["up"] + 1, :].sum(axis=1)
        expected = compute_axis_second_derivative(
            slab, coordinate_axis=shown.axes[2].values, derivative_axis=1, threshold=0.
        )
        pipeline.set_pipeline([], page_id=volume.page_id)
        self.assertTrue(pipeline.apply_async(page_id=volume.page_id)["ok"])
        result = self._derive(env, page)
        for step in (None, 10.):
            if step is not None:
                result = self._set_result_time(env, result, step, step)
            calculated = env["sd"].compute_render_model(result, data, None)
            np.testing.assert_allclose(calculated.array, expected.T, atol=0.001)

    def test_missing_upstream_recipe_never_uses_raw_signal(self):
        env = self._curved_source()
        ws, data, slicing = env["workspace"], env["data"], env["slicing"]
        volume = self._derive(env, env["home"], derivative_axis="X", threshold=0.2)
        section = slicing.create_axis_slice((0,), source_page=volume)[0]
        result = self._derive(env, ws.get_page(section.page_id))
        changed = self._set_result_time(env, result, 10., 20.)
        source = copy.deepcopy(changed.provenance["params"]["source_params"])
        recipe = source["source_3d"].pop("volume_recipe")
        with self.assertRaisesRegex(ValueError, "上游二阶导"):
            env["sd"].compute_render_model(with_params(changed, source_params=source), data, None)
        recipe.pop("threshold")
        source["source_3d"]["volume_recipe"] = recipe
        with self.assertRaisesRegex(ValueError, "参数不完整"):
            env["sd"].compute_render_model(with_params(changed, source_params=source), data, None)

    def test_static_path_derivative_has_no_time_binding(self):
        env = self.boot(static=True)
        home, _ = self.make_home(env, {})
        slicing = env["runtime"].active_instance("builtin.slicing").plugin.runtime
        xy = slicing.create_axis_slice((2,), source_page=home)[0]
        path = slicing.generate_path_slice(
            source_page=env["workspace"].get_page(xy.page_id), nodes=[(0, 1, "A"), (3, 1, "B")]
        )
        result = self._derive(env, env["workspace"].get_page(path.page_id))
        sd = env["plugin"].provider("builtin:second_derivative")
        self.assertIsNone(sd.interval_binding(result, env["axes"], kind=INTERVAL_KIND_TIME))

    def test_path_sampling_replays_frozen_volume_instead_of_raw_intensity(self):
        env = self._curved_source()
        ws, slicing = env["workspace"], env["slicing"]
        volume = self._derive(env, env["home"], derivative_axis="X", threshold=0.2)
        xy = slicing.create_axis_slice((2,), source_page=volume)[0]
        env["plugin"].runtime.set_second_derivative_threshold(volume.page_id, 0.5)
        path = slicing.generate_path_slice(
            source_page=ws.get_page(xy.page_id), nodes=[(0, 3, "A"), (6, 3, "B")]
        )
        result = self._derive(env, ws.get_page(path.page_id))
        for low, high, expected in ((0., 0., 0.16), (10., 20., 0.44)):
            changed = self._set_result_time(env, result, low, high)
            info = env["sd"].derivative_context(changed, env["data"])
            np.testing.assert_allclose(info["data_xy"], expected, atol=0.001)

    def test_second_derivative_time_and_axis_recompute_match_direct(self):
        env = self.boot()
        home, _view = self.make_home(env, {"frame_index": 0})
        sliced = env["shell"].execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home.page_id
        )
        self.assertTrue(sliced.ok, sliced.message)
        axis_pages = [env["workspace"].get_page(item.page_id) for item in (sliced.result or ())]
        target = next(p for p in axis_pages if int(p.provenance["params"].get("axis_index", -1)) == 1)
        sd = env["plugin"].runtime.create_second_derivative(target.page_id, open_view=False, activate=False)
        self.assertTrue(sd.ok, sd.message)
        sd_page = env["workspace"].get_page(sd.page_id)
        provider = env["plugin"].provider("builtin:second_derivative")
        time_binding = provider.interval_binding(sd_page, env["axes"], kind=INTERVAL_KIND_TIME)
        axis_binding = provider.interval_binding(sd_page, env["axes"], kind=INTERVAL_KIND_AXIS)
        self.assertTrue(time_binding.editable)
        self.assertIsNotNone(axis_binding)
        self.assertEqual(axis_binding.space.key, "Y")
        interval = self.interval_dict(time_binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(sd_page.page_id, time_binding.write(interval), recompute=True)
        info_time = provider.derivative_context(env["workspace"].get_page(sd_page.page_id), env["data"], None)

        # 直接创建：来源页时间区间设为同一范围后重建三向切片与二阶导
        direct_env = self.boot()
        direct_home, _v = self.make_home(direct_env, {"time_range": [1, 3]})
        direct_sliced = direct_env["shell"].execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=direct_home.page_id
        )
        self.assertTrue(direct_sliced.ok, direct_sliced.message)
        direct_axes_pages = [direct_env["workspace"].get_page(item.page_id) for item in (direct_sliced.result or ())]
        direct_target = next(p for p in direct_axes_pages if int(p.provenance["params"].get("axis_index", -1)) == 1)
        direct_sd = direct_env["plugin"].runtime.create_second_derivative(direct_target.page_id, open_view=False, activate=False)
        self.assertTrue(direct_sd.ok, direct_sd.message)
        direct_provider = direct_env["plugin"].provider("builtin:second_derivative")
        info_direct = direct_provider.derivative_context(
            direct_env["workspace"].get_page(direct_sd.page_id), direct_env["data"], None
        )
        np.testing.assert_allclose(info_time["x_values"], info_direct["x_values"], rtol=0, atol=1e-9)
        np.testing.assert_allclose(info_time["y_values"], info_direct["y_values"], rtol=0, atol=1e-9)
        np.testing.assert_allclose(info_time["data_xy"], info_direct["data_xy"], rtol=0, atol=1e-9)

        # 轴区间写回 integral_low/up/mid 并重算（独立结果页，不带时间覆盖），对照直接更新来源轴积分页
        axis_sd_receipt = env["plugin"].runtime.create_second_derivative(target.page_id, open_view=False, activate=False)
        self.assertTrue(axis_sd_receipt.ok, axis_sd_receipt.message)
        axis_sd_page = env["workspace"].get_page(axis_sd_receipt.page_id)
        axis_binding2 = provider.interval_binding(axis_sd_page, env["axes"], kind=INTERVAL_KIND_AXIS)
        self.assertIsNotNone(axis_binding2)
        new_axis = AxisInterval(
            axis_binding2.space.minimum, axis_binding2.space.maximum,
            low=axis_binding2.space.minimum, up=axis_binding2.space.maximum,
            locked=False, axis_key="Y",
        )
        updates = axis_binding2.write(new_axis)
        self.assertEqual(updates["axis_interval"]["axis_key"], "Y")
        self.assertEqual(updates["integral_low"], 0)
        self.assertEqual(updates["integral_up"], 2)
        self.assertEqual(updates["integral_mid"], 1)
        env["workspace"].update_page_params(axis_sd_page.page_id, updates, recompute=True)
        info_axis = provider.derivative_context(env["workspace"].get_page(axis_sd_page.page_id), env["data"], None)

        axis_env = self.boot()
        axis_home, _v = self.make_home(axis_env, {"frame_index": 0})
        axis_sliced = axis_env["shell"].execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=axis_home.page_id
        )
        self.assertTrue(axis_sliced.ok, axis_sliced.message)
        axis_pages2 = [axis_env["workspace"].get_page(item.page_id) for item in (axis_sliced.result or ())]
        axis_target = next(p for p in axis_pages2 if int(p.provenance["params"].get("axis_index", -1)) == 1)
        axis_env["workspace"].update_page_params(
            axis_target.page_id,
            {"low": 0, "up": 2, "mid": 1, "axis_interval": copy.deepcopy(updates["axis_interval"])},
            recompute=True,
        )
        axis_sd = axis_env["plugin"].runtime.create_second_derivative(axis_target.page_id, open_view=False, activate=False)
        self.assertTrue(axis_sd.ok, axis_sd.message)
        info_axis_direct = axis_env["plugin"].provider("builtin:second_derivative").derivative_context(
            axis_env["workspace"].get_page(axis_sd.page_id), axis_env["data"], None
        )
        np.testing.assert_allclose(info_axis["data_xy"], info_axis_direct["data_xy"], rtol=0, atol=1e-9)

    def test_second_derivative_3d_time_recompute_matches_direct(self):
        env = self.boot()
        home, _view = self.make_home(env, {"frame_index": 0})
        sd = env["plugin"].runtime.create_second_derivative(
            home.page_id, derivative_axis="E", open_view=False, activate=False
        )
        self.assertTrue(sd.ok, sd.message)
        sd_page = env["workspace"].get_page(sd.page_id)
        provider = env["plugin"].provider("builtin:second_derivative")
        time_binding = provider.interval_binding(sd_page, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(time_binding)
        self.assertTrue(time_binding.editable)
        interval = self.interval_dict(time_binding.space, 10.0, 60.0)
        env["workspace"].update_page_params(
            sd_page.page_id, time_binding.write(interval), recompute=True
        )
        info_time = provider.derivative_context(
            env["workspace"].get_page(sd_page.page_id), env["data"], None
        )
        self.assertEqual(info_time.get("view"), "3d")
        self.assertEqual(info_time.get("derivative_axis"), "E")

        # 直接创建：来源页时间区间设为同一范围后重建 3D 二阶导
        direct_env = self.boot()
        direct_home, _v = self.make_home(direct_env, {"time_range": [1, 3]})
        direct_sd = direct_env["plugin"].runtime.create_second_derivative(
            direct_home.page_id, derivative_axis="E", open_view=False, activate=False
        )
        self.assertTrue(direct_sd.ok, direct_sd.message)
        info_direct = direct_env["plugin"].provider("builtin:second_derivative").derivative_context(
            direct_env["workspace"].get_page(direct_sd.page_id), direct_env["data"], None
        )
        self.assertEqual(info_direct.get("view"), "3d")
        np.testing.assert_allclose(info_time["x_values"], info_direct["x_values"], rtol=0, atol=1e-9)
        np.testing.assert_allclose(info_time["y_values"], info_direct["y_values"], rtol=0, atol=1e-9)
        np.testing.assert_allclose(info_time["e_values"], info_direct["e_values"], rtol=0, atol=1e-9)
        np.testing.assert_allclose(info_time["data"], info_direct["data"], rtol=0, atol=1e-9)

        # 重算结果可直接渲染成三维快照
        model = provider.compute_render_model(
            env["workspace"].get_page(sd_page.page_id), env["data"], None
        )
        self.assertEqual(tuple(model.array.shape), tuple(np.asarray(info_time["data"]).shape))

    def test_second_derivative_3d_axis_override_falls_back_to_frozen_snapshot(self):
        env = self.boot()
        home, _view = self.make_home(env, {"frame_index": 0})
        sd = env["plugin"].runtime.create_second_derivative(
            home.page_id, derivative_axis="E", open_view=False, activate=False
        )
        self.assertTrue(sd.ok, sd.message)
        page = env["workspace"].get_page(sd.page_id)
        provider = env["plugin"].provider("builtin:second_derivative")
        before = provider.derivative_context(page, env["data"], None)
        self.assertEqual(before.get("view"), "3d")

        receipt = env["workspace"].update_page_params(
            page.page_id,
            {
                "axis_interval": {
                    "axis_key": "X", "low": -1.0, "up": 1.0,
                    "minimum": -1.0, "maximum": 1.0, "locked": False,
                },
                "integral_low": 0,
                "integral_up": 1,
                "slice_index": 0,
            },
            recompute=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        after = provider.derivative_context(
            env["workspace"].get_page(page.page_id), env["data"], None
        )
        # 三维页绝不因为轴区间覆盖拿到二维数据：回退冻结的三维快照。
        self.assertEqual(after.get("view"), "3d")
        np.testing.assert_allclose(after["data"], before["data"], rtol=0, atol=1e-9)

    def test_restored_pages_resolve_view_kinds_that_match_timeline_slot(self):
        from bandscope.builtin.display_controls import entry as display_entry

        env = self.boot()
        home, view_id = self.make_home(env, {"frame_index": 0})
        fixture = env["fixture"]
        self.add_selection(env, view_id, box3d_from_indices(fixture, (0, 1), (0, 2), (1, 3)))
        edc = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(edc.ok, edc.message)
        self.add_selection(env, view_id, box3d_from_indices(fixture, (2, 3), (0, 1), (0, 2)))
        comparison = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(comparison.ok, comparison.message)
        log_receipt = env["plugin"].runtime.apply_log_curve(
            comparison.page_id, open_view=False, activate=False
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        edos = env["plugin"].runtime.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(edos.ok, edos.message)
        sd = env["plugin"].runtime.create_second_derivative(
            home.page_id, derivative_axis="E", open_view=False, activate=False
        )
        self.assertTrue(sd.ok, sd.message)

        timeline_slot = next(
            item
            for item in display_entry.build_slot_contributions()
            if item.item_id == "anchor:bottom.timeline"
        )
        expected = {
            edc.page_id: ("builtin:edc_curve", "1d"),
            comparison.page_id: ("builtin:curve_comparison_1d", "custom"),
            log_receipt.page_id: ("builtin:log_curve", "custom"),
            edos.page_id: ("builtin:energy_dos", "1d"),
            sd.page_id: ("builtin:second_derivative", "3d"),
        }
        for page_id, (page_kind, view_kind) in expected.items():
            with self.subTest(page_kind=page_kind):
                activated = env["workspace"].activate_page(page_id)
                self.assertTrue(activated.ok, activated.message)
                context = env["shell"].workspace_context()
                self.assertEqual(context.page_kind, page_kind)
                self.assertEqual(context.view_kind, view_kind)
                self.assertTrue(timeline_slot.when.matches(context), f"{page_kind}:{view_kind}")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()