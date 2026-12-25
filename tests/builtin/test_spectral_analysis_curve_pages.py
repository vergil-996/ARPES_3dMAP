# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 曲线页服务（builtin.spectral_analysis.curve_pages）验收。"""
from __future__ import annotations

import copy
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

from bandscope.builtin.spectral_analysis.common import MAX_POINTS, canonical_kind
from bandscope.contracts.services import CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import CropSelection
from bandscope.core.interval_binding import INTERVAL_KIND_TIME
from bandscope.core.result_1d import should_flip_1d_x
from bandscope.kernel.lifecycle import KernelRuntime
from tests.integration._v2_slice_support import write_synthetic_4d
from tests.support.environment import isolate_runtime

SERVICE_ID = "builtin.spectral_analysis.curve_pages"


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def box3d_from_indices(fixture: dict, x_range, y_range, e_range) -> CropSelection:
    coords = {"X": fixture["kx"], "Y": fixture["ky"], "E": fixture["E"]}
    bounds = []
    for key, indices in zip(("X", "Y", "E"), (x_range, y_range, e_range)):
        values = np.asarray(coords[key], dtype=np.float64)
        low = float(values[int(indices[0])])
        high = float(values[int(indices[1])])
        bounds.extend(sorted((low, high)))
    return CropSelection("3d", ("X", "Y", "E"), tuple(bounds))


def make_curve(
    curve_id: str,
    *,
    x,
    y,
    label: str | None = None,
    x_axis_key: str = "E",
    xlabel: str = "E (eV)",
) -> dict:
    return {
        "curve_kind": "builtin:edc_curve",
        "curve_id": curve_id,
        "title": label or curve_id,
        "source_title": label or curve_id,
        "label": label or curve_id,
        "xlabel": xlabel,
        "x_axis_key": x_axis_key,
        "x_data": [float(v) for v in x],
        "y_data": [float(v) for v in y],
        "is_base": False,
        "palette_slot": 0,
    }


class CurvePagesServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        isolate_runtime()
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-curve-pages-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self):
        data_root = self.tmp_root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.spectral_analysis", receipt.activated)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        shell = runtime.services.lookup(CORE_SHELL)
        instance = runtime.active_instance("builtin.spectral_analysis")
        plugin = instance.plugin
        fixture = write_synthetic_4d(self.tmp_root / "syn4d.npz", shape=(4, 3, 5, 4))
        loaded = data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        service = runtime.services.lookup(SERVICE_ID)
        self.assertIsNotNone(service)
        return {
            "runtime": runtime,
            "workspace": workspace,
            "data": data,
            "shell": shell,
            "plugin": plugin,
            "context": instance.context,
            "service": service,
            "fixture": fixture,
            "source_id": loaded.source_id,
            "axes": data.list_axes(loaded.source_id),
        }

    @staticmethod
    def make_home(env, params, *, open_view=False, activate=False):
        receipt = env["workspace"].create_page(
            "builtin:home",
            source_id=env["source_id"],
            params=dict(params),
            title="主页",
            open_view=open_view,
            activate=activate,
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

    def create_edc_single(self, env):
        home, view_id = self.make_home(env, {"frame_index": 0}, open_view=True, activate=True)
        self.add_selection(
            env, view_id, box3d_from_indices(env["fixture"], (0, 1), (0, 2), (1, 3))
        )
        receipt = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(receipt.ok, receipt.message)
        page = env["workspace"].get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:edc_curve")
        return page, home

    def create_edc_comparison(self, env):
        home, view_id = self.make_home(env, {"frame_index": 0}, open_view=True, activate=True)
        self.add_selection(
            env, view_id, box3d_from_indices(env["fixture"], (0, 1), (0, 2), (1, 3))
        )
        self.add_selection(
            env, view_id, box3d_from_indices(env["fixture"], (2, 3), (0, 2), (1, 3))
        )
        receipt = env["plugin"].runtime.create_edc(home.page_id, open_view=False, activate=False)
        self.assertTrue(receipt.ok, receipt.message)
        page = env["workspace"].get_page(receipt.page_id)
        self.assertEqual(page.page_kind, "builtin:curve_comparison_1d")
        return page, home

    def create_energy_dos(self, env):
        home, _view_id = self.make_home(env, {"frame_index": 0})
        receipt = env["plugin"].runtime.create_energy_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(receipt.page_id), home

    def create_slice_dos(self, env):
        home, view_id = self.make_home(env, {"frame_index": 0}, open_view=True, activate=True)
        self.add_selection(
            env, view_id, box3d_from_indices(env["fixture"], (0, 1), (0, 2), (1, 3))
        )
        receipt = env["plugin"].runtime.create_slice_dos(home.page_id, open_view=False, activate=False)
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(receipt.page_id), home

    def create_generic_curve(self, env, **overrides):
        base = make_curve(
            "main",
            x=[-1.0, 0.0, 1.0],
            y=[1.0, 2.0, 3.0],
            label="拟合",
            x_axis_key="E",
            xlabel="E (eV)",
        )
        base["curve_kind"] = "builtin:generic_curve"
        base.update(overrides)
        params = {"base_curve": base}
        receipt = env["workspace"].create_page(
            "builtin:generic_curve", params=params, title="通用曲线", open_view=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(receipt.page_id)

    def create_generic_curves(self, env, *, x=(0.0, 1.0, 2.0), labels=("A", "B")):
        series = []
        for index, label in enumerate(labels):
            series.append(
                {
                    "label": label,
                    "x_data": [float(v) for v in x],
                    "y_data": [float(v) * (index + 1) for v in x],
                }
            )
        params = {
            "curves": {
                "xlabel": "E (eV)",
                "ylabel": "Intensity (a.u.)",
                "series": series,
            }
        }
        receipt = env["workspace"].create_page(
            "builtin:generic_curves", params=params, title="曲线组", open_view=False
        )
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(receipt.page_id)

    def create_manual_comparison(self, env, *, policy="per_curve", shared=True):
        x = [0.8, 0.0, -0.8]
        base = make_curve("base", x=x, y=[3.0, 4.0, 5.0], label="基准")
        overlay1 = make_curve("overlay-1", x=x, y=[6.0, 7.0, 8.0], label="叠加1")
        overlay2 = make_curve("overlay-2", x=x, y=[9.0, 10.0, 11.0], label="叠加2")
        base["is_base"] = True
        base["palette_slot"] = 0
        overlay1["palette_slot"] = 1
        overlay2["palette_slot"] = 2
        params = {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": policy,
            "base_curve": base,
            "overlay_curves": [overlay1, overlay2],
        }
        receipt = env["workspace"].create_page(
            "builtin:curve_comparison_1d",
            source_id=env["source_id"],
            params=params,
            title="比较",
            open_view=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return env["workspace"].get_page(receipt.page_id)

    def params_of(self, env, page_id):
        page = env["workspace"].get_page(page_id)
        return copy.deepcopy(dict(page.provenance.get("params") or {}))

    def apply_time_interval(self, env, page_id, kind, *, low=10.0, up=60.0):
        page = env["workspace"].get_page(page_id)
        provider = env["plugin"].provider(kind)
        binding = provider.interval_binding(page, env["axes"], kind=INTERVAL_KIND_TIME)
        self.assertIsNotNone(binding)
        interval = AxisInterval(
            binding.space.minimum,
            binding.space.maximum,
            low=low,
            up=up,
            locked=False,
            axis_key="delay",
        )
        receipt = env["workspace"].update_page_params(
            page_id, binding.write(interval), recompute=True
        )
        self.assertTrue(receipt.ok, receipt.message)

    def provider_context(self, env, page_id):
        page = env["workspace"].get_page(page_id)
        kind = canonical_kind(page.page_kind)
        provider = env["plugin"].provider(kind)
        if kind in (
            "builtin:curve_comparison_1d",
            "builtin:log_curve",
            "builtin:generic_curves",
        ):
            context = provider.compute_context(page, env["data"], None)
        else:
            context = provider._build_context(page, env["data"], None)
        return page, context

    def assert_consistency(self, env, page_id, *, recomputable, expected_x):
        result = env["service"].read_curve_axes(page_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["recomputable"], bool(recomputable))
        for curve in result["curves"]:
            self.assertEqual(curve["recomputable"], bool(recomputable))
        _page, context = self.provider_context(env, page_id)
        if context.get("view") == "1d":
            context_x = np.asarray(context.get("x_data"), dtype=np.float64)
            np.testing.assert_allclose(context_x, np.asarray(expected_x, dtype=np.float64))
        else:
            for curve in context.get("curves") or ():
                np.testing.assert_allclose(
                    np.asarray(curve.get("x_data"), dtype=np.float64),
                    np.asarray(expected_x, dtype=np.float64),
                )
        for curve in result["curves"]:
            np.testing.assert_allclose(
                np.asarray(curve["x_data"], dtype=np.float64),
                np.asarray(context.get("x_data") if context.get("view") == "1d" else (context.get("curves") or [])[0].get("x_data"), dtype=np.float64),
            )
        return result, context

    # ------------------------------------------------------------------ 注册与读取
    def test_service_registered_and_proxy_callable(self):
        env = self.boot()
        service = env["service"]
        self.assertEqual(getattr(service, "service_id", ""), SERVICE_ID)
        self.assertTrue(service.health_check())
        proxy = env["context"].get_service(SERVICE_ID, required=False)
        self.assertIsNotNone(proxy)
        missing = proxy.read_curve_axes("missing-page")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "not_found")

    def test_read_edc_single_page_and_unmirrored_x(self):
        env = self.boot()
        page, _home = self.create_edc_single(env)
        params = self.params_of(env, page.page_id)
        raw_x = list(params["base_curve"]["x_data"])

        result = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ok")
        self.assertEqual(result["page_id"], page.page_id)
        self.assertEqual(result["page_kind"], "builtin:edc_curve")
        self.assertEqual(result["view"], "1d")
        self.assertEqual(result["x_axis_key"], "E")
        self.assertEqual(result["x_unit"], "eV")
        self.assertFalse(result["e_flipped"])
        self.assertFalse(result["recomputable"])
        self.assertEqual(result["x_match_policy"], "shared")
        self.assertEqual(result["source_id"], env["source_id"])
        self.assertEqual(len(result["curves"]), 1)
        curve = result["curves"][0]
        self.assertEqual(curve["curve_id"], params["base_curve"]["curve_id"])
        self.assertEqual(result["base_curve_id"], curve["curve_id"])
        self.assertTrue(curve["is_base"])
        self.assertTrue(bool(curve["label"]))
        self.assertEqual(curve["x_data"], raw_x)
        self.assertEqual(len(curve["y_data"]), len(raw_x))
        self.assertEqual(curve["source_id"], env["source_id"])
        self.assertFalse(curve["recomputable"])

        # 页面开启 E 翻转后仍返回未镜像物理值，只置 e_flipped 标记
        env["workspace"].update_page_params(page.page_id, {"e_flipped": True}, recompute=False)
        flipped = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(flipped["ok"], flipped)
        self.assertTrue(flipped["e_flipped"])
        self.assertEqual(flipped["curves"][0]["x_data"], raw_x)

        # 带时间覆盖且冻结来源元数据完整时才是可重算页
        self.apply_time_interval(env, page.page_id, "builtin:edc_curve")
        recomputable = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(recomputable["ok"], recomputable)
        self.assertTrue(recomputable["recomputable"])
        self.assertTrue(recomputable["curves"][0]["recomputable"])

        # 来源页不可用时 recomputable 变为 False
        env["workspace"].update_page_params(
            page.page_id, {"source_page_id": "missing-source"}, recompute=False
        )
        unavailable = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(unavailable["ok"], unavailable)
        self.assertFalse(unavailable["recomputable"])
        self.assertFalse(unavailable["curves"][0]["recomputable"])

    def test_read_energy_dos_page(self):
        env = self.boot()
        page, _home = self.create_energy_dos(env)
        params = self.params_of(env, page.page_id)
        result = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["page_kind"], "builtin:energy_dos")
        self.assertEqual(result["view"], "1d")
        self.assertEqual(result["x_axis_key"], "E")
        self.assertEqual(result["x_unit"], "eV")
        self.assertFalse(result["e_flipped"])
        self.assertFalse(result["recomputable"])
        self.assertEqual(result["x_match_policy"], "shared")
        self.assertEqual(result["source_id"], env["source_id"])
        curve = result["curves"][0]
        self.assertEqual(curve["curve_id"], params["base_curve"]["curve_id"])
        self.assertEqual(result["base_curve_id"], curve["curve_id"])
        self.assertTrue(curve["is_base"])
        self.assertEqual(curve["x_data"], list(params["base_curve"]["x_data"]))
        self.assertEqual(curve["x_data"], [1.6, 0.8, 0.0, -0.8, -1.6])

    def test_read_slice_dos_returns_scan_axis(self):
        env = self.boot()
        page, _home = self.create_slice_dos(env)
        params = self.params_of(env, page.page_id)
        result = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["page_kind"], "builtin:slice_dos")
        self.assertEqual(result["view"], "1d")
        self.assertEqual(result["x_axis_key"], "delay")
        self.assertEqual(result["x_unit"], "fs")
        self.assertEqual(result["x_match_policy"], "shared")
        self.assertEqual(result["source_id"], env["source_id"])
        curve = result["curves"][0]
        self.assertEqual(curve["curve_id"], "main")
        self.assertTrue(curve["is_base"])
        self.assertEqual(curve["x_data"], list(params["measured_scan"]["x"]))

        # 非 E 轴不参与翻转镜像
        env["workspace"].update_page_params(page.page_id, {"e_flipped": True}, recompute=False)
        result_flip = env["service"].read_curve_axes(page.page_id)
        self.assertFalse(result_flip["e_flipped"])
        self.assertEqual(result_flip["curves"][0]["x_data"], list(params["measured_scan"]["x"]))

    def test_read_generic_curve_and_generic_curves_pages(self):
        env = self.boot()
        single = self.create_generic_curve(env)
        single_result = env["service"].read_curve_axes(single.page_id)
        self.assertTrue(single_result["ok"], single_result)
        self.assertEqual(single_result["page_kind"], "builtin:generic_curve")
        self.assertEqual(single_result["view"], "1d")
        self.assertEqual(single_result["x_axis_key"], "E")
        self.assertEqual(single_result["x_unit"], "eV")
        self.assertFalse(single_result["recomputable"])
        self.assertEqual(single_result["x_match_policy"], "shared")
        self.assertIsNone(single_result["source_id"])
        self.assertEqual(single_result["base_curve_id"], "main")
        self.assertEqual(
            single_result["curves"][0],
            {
                "curve_id": "main",
                "is_base": True,
                "label": "拟合",
                "x_data": [-1.0, 0.0, 1.0],
                "y_data": [1.0, 2.0, 3.0],
                "source_id": None,
                "recomputable": False,
            },
        )

        group = self.create_generic_curves(env)
        group_result = env["service"].read_curve_axes(group.page_id)
        self.assertTrue(group_result["ok"], group_result)
        self.assertEqual(group_result["page_kind"], "builtin:generic_curves")
        self.assertEqual(group_result["view"], "curves")
        # generic_curves 上下文不带轴键：横轴角色按标签解析（供调用方判断是否为 E）；
        # 翻转判定仍与渲染器同源（上下文无显式轴键 → 不镜像）。
        self.assertEqual(group_result["x_axis_key"], "E")
        self.assertEqual(group_result["x_unit"], "eV")
        self.assertFalse(group_result["recomputable"])
        self.assertEqual(group_result["x_match_policy"], "shared")
        self.assertEqual(group_result["base_curve_id"], "plugin:1")
        self.assertIsNone(group_result["source_id"])
        self.assertEqual(
            [curve["curve_id"] for curve in group_result["curves"]],
            ["plugin:1", "plugin:2"],
        )
        self.assertEqual(
            [curve["is_base"] for curve in group_result["curves"]], [True, False]
        )
        self.assertEqual(
            [curve["label"] for curve in group_result["curves"]], ["A", "B"]
        )
        for curve in group_result["curves"]:
            self.assertEqual(curve["x_data"], [0.0, 1.0, 2.0])
            self.assertFalse(curve["recomputable"])
            self.assertIsNone(curve["source_id"])

        env["workspace"].update_page_params(group.page_id, {"e_flipped": True}, recompute=False)
        flipped = env["service"].read_curve_axes(group.page_id)
        self.assertFalse(flipped["e_flipped"])
        self.assertEqual(flipped["curves"][0]["x_data"], [0.0, 1.0, 2.0])

    def test_read_comparison_and_log_recomputable_with_time_override(self):
        env = self.boot()
        comparison, _home = self.create_edc_comparison(env)
        c_params = self.params_of(env, comparison.page_id)
        c_result = env["service"].read_curve_axes(comparison.page_id)
        self.assertTrue(c_result["ok"], c_result)
        self.assertEqual(c_result["page_kind"], "builtin:curve_comparison_1d")
        self.assertEqual(c_result["view"], "curves")
        self.assertEqual(c_result["x_axis_key"], "E")
        self.assertEqual(c_result["x_unit"], "eV")
        self.assertEqual(c_result["x_match_policy"], "per_curve")
        self.assertEqual(len(c_result["curves"]), 2)
        self.assertFalse(c_result["recomputable"])
        self.assertFalse(any(curve["recomputable"] for curve in c_result["curves"]))
        base_id = c_params["base_curve"]["curve_id"]
        self.assertEqual(c_result["base_curve_id"], base_id)
        self.assertTrue(c_result["curves"][0]["is_base"])
        self.assertFalse(c_result["curves"][1]["is_base"])
        self.assertEqual(
            [curve["curve_id"] for curve in c_result["curves"]],
            [base_id, c_params["overlay_curves"][0]["curve_id"]],
        )
        self.assertEqual(c_result["curves"][0]["x_data"], list(c_params["base_curve"]["x_data"]))

        # 写入时间区间覆盖后：provider 上下文按冻结 EDC 来源重算，页面/逐曲线 recomputable 为 True
        provider = env["plugin"].provider("builtin:curve_comparison_1d")
        binding = provider.interval_binding(
            env["workspace"].get_page(comparison.page_id), env["axes"], kind=INTERVAL_KIND_TIME
        )
        self.assertIsNotNone(binding)
        interval = AxisInterval(binding.space.minimum, binding.space.maximum, low=10.0, up=60.0, locked=False, axis_key="delay")
        written = binding.write(interval)
        env["workspace"].update_page_params(comparison.page_id, written, recompute=True)
        c_recomputed = env["service"].read_curve_axes(comparison.page_id)
        self.assertTrue(c_recomputed["ok"], c_recomputed)
        self.assertTrue(c_recomputed["recomputable"])
        self.assertTrue(all(curve["recomputable"] for curve in c_recomputed["curves"]))
        self.assertEqual(c_recomputed["curves"][0]["x_data"], list(c_params["base_curve"]["x_data"]))

        # 对数页：同一批冻结 EDC 来源 + log10 元数据
        log_receipt = env["plugin"].runtime.apply_log_curve(
            comparison.page_id, open_view=False, activate=False
        )
        # 上面写入了 time_interval；为单独验证无覆盖时的 False，先新建一个干净比较页
        log_page = env["workspace"].get_page(log_receipt.page_id)
        log_result = env["service"].read_curve_axes(log_page.page_id)
        self.assertTrue(log_result["ok"], log_result)
        self.assertEqual(log_result["page_kind"], "builtin:log_curve")
        self.assertEqual(log_result["view"], "curves")
        self.assertEqual(log_result["x_axis_key"], "E")
        self.assertEqual(log_result["x_unit"], "eV")
        self.assertEqual(log_result["x_match_policy"], "per_curve")
        self.assertEqual(len(log_result["curves"]), 2)
        # 从带 time_interval 的比较页生成 → 已有覆盖 + 冻结元数据 → 可重算
        self.assertTrue(log_result["recomputable"])

        # 去掉 log_base 后 edc_recomputable(require_log10=True) 不成立
        env["workspace"].update_page_params(log_page.page_id, {"log_base": ""}, recompute=False)
        log_not_recomputable = env["service"].read_curve_axes(log_page.page_id)
        self.assertTrue(log_not_recomputable["ok"], log_not_recomputable)
        self.assertFalse(log_not_recomputable["recomputable"])

        # 无时间覆盖的比较页生成的对数页 recomputable 为 False
        clean_cmp, _home2 = self.create_edc_comparison(env)
        clean_log_receipt = env["plugin"].runtime.apply_log_curve(
            clean_cmp.page_id, open_view=False, activate=False
        )
        self.assertTrue(clean_log_receipt.ok, clean_log_receipt.message)
        clean_log = env["service"].read_curve_axes(clean_log_receipt.page_id)
        self.assertTrue(clean_log["ok"], clean_log)
        self.assertFalse(clean_log["recomputable"])
        self.assertFalse(any(curve["recomputable"] for curve in clean_log["curves"]))

        # 比较页缺少 curve_metadata 时冻结判定为 False
        env["workspace"].update_page_params(clean_cmp.page_id, {"curve_metadata": []}, recompute=False)
        broken = env["service"].read_curve_axes(clean_cmp.page_id)
        self.assertTrue(broken["ok"], broken)
        self.assertFalse(broken["recomputable"])

    def test_read_missing_and_unsupported_pages_do_not_raise(self):
        env = self.boot()
        home, _view = self.make_home(env, {"frame_index": 0})
        missing = env["service"].read_curve_axes("does-not-exist")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "not_found")
        self.assertIn("message", missing)
        blank = env["service"].read_curve_axes("")
        self.assertFalse(blank["ok"])
        self.assertEqual(blank["code"], "not_found")
        unsupported = env["service"].read_curve_axes(home.page_id)
        self.assertFalse(unsupported["ok"])
        self.assertEqual(unsupported["code"], "unsupported_page")
        self.assertEqual(unsupported["page_kind"], "builtin:home")

    # ------------------------------------------------------------------ 写入
    def test_write_single_curve_root_params_and_unit(self):
        env = self.boot()
        page, _home = self.create_edc_single(env)
        before = self.params_of(env, page.page_id)
        curve_id = before["base_curve"]["curve_id"]
        new_x = [0.9, 0.1, -0.7]
        result = env["service"].write_curve_x(
            page.page_id, [{"curve_id": curve_id, "x_data": new_x}], "meV"
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ok")
        after = self.params_of(env, page.page_id)
        self.assertEqual(after["base_curve"]["x_data"], new_x)
        self.assertEqual(after["base_curve"]["x_unit"], "meV")
        self.assertEqual(after["base_curve"]["y_data"], before["base_curve"]["y_data"])
        self.assertEqual(after["base_curve"]["curve_id"], curve_id)
        reread = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(reread["ok"], reread)
        self.assertEqual(reread["x_unit"], "meV")
        self.assertEqual(reread["curves"][0]["x_data"], new_x)
        self.assertEqual(reread["curves"][0]["y_data"], before["base_curve"]["y_data"])

        # generic_curve 同样按 base_curve 写入
        generic = self.create_generic_curve(env)
        g_before = self.params_of(env, generic.page_id)
        g_new_x = [-2.0, 0.0, 2.0]
        g_result = env["service"].write_curve_x(
            generic.page_id, [{"curve_id": "main", "x_data": g_new_x}], "eV"
        )
        self.assertTrue(g_result["ok"], g_result)
        g_after = self.params_of(env, generic.page_id)
        self.assertEqual(g_after["base_curve"]["x_data"], g_new_x)
        self.assertEqual(g_after["base_curve"]["y_data"], g_before["base_curve"]["y_data"])

    def test_write_partial_per_curve_and_atomic_rejection(self):
        env = self.boot()
        page = self.create_manual_comparison(env, policy="per_curve")
        before = self.params_of(env, page.page_id)
        new_x = [1.0, 0.0, -1.5]
        # 仅写 overlay-1：base 与 overlay-2 保持不动
        result = env["service"].write_curve_x(
            page.page_id, [{"curve_id": "overlay-1", "x_data": new_x}], "eV"
        )
        self.assertTrue(result["ok"], result)
        after = self.params_of(env, page.page_id)
        self.assertEqual(after["base_curve"]["x_data"], before["base_curve"]["x_data"])
        self.assertEqual(after["overlay_curves"][0]["x_data"], new_x)
        self.assertEqual(after["overlay_curves"][1]["x_data"], before["overlay_curves"][1]["x_data"])
        self.assertEqual(after["base_curve"], before["base_curve"])

        # 同时提交合法与非法曲线（长度不一致）必须整体拒绝，页面参数不变
        snapshot = self.params_of(env, page.page_id)
        bad = env["service"].write_curve_x(
            page.page_id,
            [
                {"curve_id": "base", "x_data": [2.0, 0.0, -2.0]},
                {"curve_id": "overlay-1", "x_data": [1.0, 0.0]},
            ],
            "eV",
        )
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["code"], "length_mismatch")
        self.assertEqual(self.params_of(env, page.page_id), snapshot)

        unknown = env["service"].write_curve_x(
            page.page_id,
            [
                {"curve_id": "base", "x_data": [2.0, 0.0, -2.0]},
                {"curve_id": "no-such", "x_data": [1.0, 0.0, -1.0]},
            ],
            "eV",
        )
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["code"], "curve_not_found")
        self.assertEqual(self.params_of(env, page.page_id), snapshot)

        bad_values = env["service"].write_curve_x(
            page.page_id,
            [{"curve_id": "base", "x_data": [1.0, float("nan"), 3.0]}],
            "eV",
        )
        self.assertFalse(bad_values["ok"])
        self.assertEqual(bad_values["code"], "invalid_params")
        self.assertEqual(self.params_of(env, page.page_id), snapshot)

    def test_write_shared_comparison_updates_whole_page(self):
        env = self.boot()
        page = self.create_manual_comparison(env, policy="shared")
        before = self.params_of(env, page.page_id)
        result = env["service"].read_curve_axes(page.page_id)
        self.assertEqual(result["x_match_policy"], "shared")
        self.assertEqual(len(result["curves"]), 3)
        new_x = [1.2, 0.0, -1.2]
        # 只提交基准曲线，shared 页整页横轴一起更新
        written = env["service"].write_curve_x(
            page.page_id, [{"curve_id": "base", "x_data": new_x}], "eV"
        )
        self.assertTrue(written["ok"], written)
        after = self.params_of(env, page.page_id)
        self.assertEqual(after["base_curve"]["x_data"], new_x)
        for index in range(2):
            self.assertEqual(after["overlay_curves"][index]["x_data"], new_x)
            self.assertEqual(
                after["overlay_curves"][index]["y_data"],
                before["overlay_curves"][index]["y_data"],
            )
        reread = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(reread["ok"], reread)
        self.assertEqual(
            [curve["x_data"] for curve in reread["curves"]], [new_x, new_x, new_x]
        )

        # 多条曲线给出不同横轴 → 拒绝且不改页面
        snapshot = self.params_of(env, page.page_id)
        conflict = env["service"].write_curve_x(
            page.page_id,
            [
                {"curve_id": "base", "x_data": [1.0, 0.0, -1.0]},
                {"curve_id": "overlay-1", "x_data": [2.0, 0.0, -2.0]},
            ],
            "eV",
        )
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["code"], "x_mismatch")
        self.assertEqual(self.params_of(env, page.page_id), snapshot)

        # 长度不一致 → 拒绝且不改页面
        wrong_length = env["service"].write_curve_x(
            page.page_id, [{"curve_id": "base", "x_data": [1.0, 0.0]}], "eV"
        )
        self.assertFalse(wrong_length["ok"])
        self.assertEqual(wrong_length["code"], "length_mismatch")
        self.assertEqual(self.params_of(env, page.page_id), snapshot)

        # 多条曲线给出相同横轴 → 通过（shared 全页更新）
        same_x = [1.5, 0.0, -1.5]
        both = env["service"].write_curve_x(
            page.page_id,
            [
                {"curve_id": "base", "x_data": same_x},
                {"curve_id": "overlay-2", "x_data": same_x},
            ],
            "eV",
        )
        self.assertTrue(both["ok"], both)
        after_both = self.params_of(env, page.page_id)
        self.assertEqual(after_both["base_curve"]["x_data"], same_x)
        for index in range(2):
            self.assertEqual(after_both["overlay_curves"][index]["x_data"], same_x)

    def test_write_shared_comparison_recovers_dropped_mismatched_overlay(self):
        env = self.boot()
        # shared 页里叠加曲线与基准横轴不一致 → 提供者上下文过滤掉叠加曲线
        params = {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": "shared",
            "base_curve": make_curve("base", x=[0.8, 0.0, -0.8], y=[3.0, 4.0, 5.0], label="基准"),
            "overlay_curves": [
                make_curve("overlay-bad", x=[0.8, 0.2, -0.8], y=[6.0, 7.0, 8.0], label="叠加"),
            ],
        }
        params["base_curve"]["is_base"] = True
        receipt = env["workspace"].create_page(
            "builtin:curve_comparison_1d",
            source_id=env["source_id"],
            params=params,
            title="比较（横轴不一致）",
            open_view=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        before = env["service"].read_curve_axes(receipt.page_id)
        self.assertTrue(before["ok"], before)
        self.assertEqual([curve["curve_id"] for curve in before["curves"]], ["base"])
        self.assertEqual(before["x_match_policy"], "shared")

        new_x = [1.0, 0.0, -1.0]
        written = env["service"].write_curve_x(
            receipt.page_id, [{"curve_id": "base", "x_data": new_x}], "eV"
        )
        self.assertTrue(written["ok"], written)
        after = env["service"].read_curve_axes(receipt.page_id)
        self.assertTrue(after["ok"], after)
        self.assertEqual(
            [curve["curve_id"] for curve in after["curves"]],
            ["base", "overlay-bad"],
        )
        self.assertEqual(
            [curve["x_data"] for curve in after["curves"]], [new_x, new_x]
        )

    def test_write_generic_curves_shared_and_log_page(self):
        env = self.boot()
        group = self.create_generic_curves(env)
        before = self.params_of(env, group.page_id)
        new_x = [0.5, 1.5, 2.5]
        result = env["service"].write_curve_x(
            group.page_id, [{"curve_id": "plugin:2", "x_data": new_x}], "meV"
        )
        self.assertTrue(result["ok"], result)
        after = self.params_of(env, group.page_id)
        self.assertEqual(after["curves"]["x_unit"], "meV")
        for index in range(2):
            self.assertEqual(after["curves"]["series"][index]["x_data"], new_x)
            self.assertEqual(
                after["curves"]["series"][index]["y_data"],
                before["curves"]["series"][index]["y_data"],
            )
        reread = env["service"].read_curve_axes(group.page_id)
        self.assertTrue(reread["ok"], reread)
        self.assertEqual(reread["x_unit"], "meV")
        self.assertEqual(
            [curve["x_data"] for curve in reread["curves"]], [new_x, new_x]
        )
        snapshot = self.params_of(env, group.page_id)
        rejected = env["service"].write_curve_x(
            group.page_id, [{"curve_id": "plugin:1", "x_data": [0.0, 1.0]}], "eV"
        )
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "length_mismatch")
        self.assertEqual(self.params_of(env, group.page_id), snapshot)

        # 对数页按 base_curve / overlay_curves 结构写入，per_curve 只写 base
        comparison, _home = self.create_edc_comparison(env)
        log_receipt = env["plugin"].runtime.apply_log_curve(
            comparison.page_id, open_view=False, activate=False
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_params = self.params_of(env, log_receipt.page_id)
        log_read = env["service"].read_curve_axes(log_receipt.page_id)
        self.assertEqual(log_read["view"], "curves")
        self.assertEqual(log_read["x_match_policy"], "per_curve")
        base_id = log_params["base_curve"]["curve_id"]
        overlay_id = log_params["overlay_curves"][0]["curve_id"]
        log_new_x = [0.85, 0.05, -0.75]
        log_write = env["service"].write_curve_x(
            log_receipt.page_id, [{"curve_id": base_id, "x_data": log_new_x}], "eV"
        )
        self.assertTrue(log_write["ok"], log_write)
        log_after = self.params_of(env, log_receipt.page_id)
        self.assertEqual(log_after["base_curve"]["x_data"], log_new_x)
        self.assertEqual(
            log_after["overlay_curves"][0]["x_data"],
            log_params["overlay_curves"][0]["x_data"],
        )
        self.assertEqual(log_after["overlay_curves"][0]["curve_id"], overlay_id)

    def test_write_unknown_and_unsupported_page_failures(self):
        env = self.boot()
        home, _view = self.make_home(env, {"frame_index": 0})
        missing = env["service"].write_curve_x(
            "missing", [{"curve_id": "main", "x_data": [0.0, 1.0]}], "eV"
        )
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], "not_found")
        unsupported = env["service"].write_curve_x(
            home.page_id, [{"curve_id": "main", "x_data": [0.0, 1.0]}], "eV"
        )
        self.assertFalse(unsupported["ok"])
        self.assertEqual(unsupported["code"], "unsupported_page")
        page = self.create_manual_comparison(env, policy="per_curve")
        empty = env["service"].write_curve_x(page.page_id, [], "eV")
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["code"], "invalid_params")
        duplicate = env["service"].write_curve_x(
            page.page_id,
            [
                {"curve_id": "base", "x_data": [1.0, 0.0, -1.0]},
                {"curve_id": "base", "x_data": [1.0, 0.0, -1.0]},
            ],
            "eV",
        )
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["code"], "invalid_params")

    def test_generic_curves_rejects_non_monotonic_and_duplicate_x(self):
        env = self.boot()
        group = self.create_generic_curves(env)
        before = self.params_of(env, group.page_id)
        for bad_x in ([0.0, 2.0, 1.0], [0.0, 0.0, 2.0]):
            res = env["service"].write_curve_x(
                group.page_id, [{"curve_id": "plugin:1", "x_data": bad_x}], "eV"
            )
            self.assertFalse(res["ok"], bad_x)
            self.assertEqual(res["code"], "invalid_params")
            self.assertEqual(self.params_of(env, group.page_id), before)
        reread = env["service"].read_curve_axes(group.page_id)
        self.assertTrue(reread["ok"], reread)
        self.assertEqual(reread["curves"][0]["x_data"], [0.0, 1.0, 2.0])

        # 比较页同样经过候选参数归一化校验
        comparison = self.create_manual_comparison(env, policy="per_curve")
        cmp_before = self.params_of(env, comparison.page_id)
        bad_cmp = env["service"].write_curve_x(
            comparison.page_id,
            [{"curve_id": "base", "x_data": [0.0, 2.0, 1.0]}],
            "eV",
        )
        self.assertFalse(bad_cmp["ok"])
        self.assertEqual(bad_cmp["code"], "invalid_params")
        self.assertEqual(self.params_of(env, comparison.page_id), cmp_before)

    def test_write_shared_filtered_overlay_length_mismatch_rejected(self):
        env = self.boot()
        params = {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": "shared",
            "base_curve": make_curve(
                "base", x=[0.8, 0.0, -0.8], y=[3.0, 4.0, 5.0], label="基准"
            ),
            "overlay_curves": [
                make_curve("overlay-short", x=[0.8, -0.8], y=[6.0, 7.0], label="短叠加"),
            ],
        }
        params["base_curve"]["is_base"] = True
        receipt = env["workspace"].create_page(
            "builtin:curve_comparison_1d",
            source_id=env["source_id"],
            params=params,
            title="比较（长度不同）",
            open_view=False,
        )
        self.assertTrue(receipt.ok, receipt.message)
        before_read = env["service"].read_curve_axes(receipt.page_id)
        self.assertTrue(before_read["ok"], before_read)
        self.assertEqual([curve["curve_id"] for curve in before_read["curves"]], ["base"])
        self.assertEqual(before_read["x_match_policy"], "shared")
        snapshot = self.params_of(env, receipt.page_id)
        rejected = env["service"].write_curve_x(
            receipt.page_id, [{"curve_id": "base", "x_data": [1.0, 0.0, -1.0]}], "eV"
        )
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "length_mismatch")
        self.assertEqual(self.params_of(env, receipt.page_id), snapshot)

    def test_slice_dos_write_rejected_and_read_keeps_scan_axis(self):
        env = self.boot()
        page, _home = self.create_slice_dos(env)
        before = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(before["ok"], before)
        self.assertEqual(before["x_axis_key"], "delay")
        snapshot = self.params_of(env, page.page_id)
        rejected = env["service"].write_curve_x(
            page.page_id,
            [{"curve_id": "main", "x_data": [0.0, 5.0, 15.0, 30.0]}],
            "fs",
        )
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "unsupported_page")
        self.assertEqual(self.params_of(env, page.page_id), snapshot)
        after = env["service"].read_curve_axes(page.page_id)
        self.assertTrue(after["ok"], after)
        self.assertEqual(after["x_axis_key"], "delay")
        self.assertEqual(after["curves"][0]["x_data"], [0.0, 10.0, 25.0, 60.0])

    def test_unit_label_sync_clear_and_per_curve_contract(self):
        env = self.boot()
        generic = self.create_generic_curve(env, xlabel="Energy (eV)")
        env["workspace"].update_page_params(
            generic.page_id, {"source_coord_units": {"E": "eV"}}, recompute=False
        )
        initial = env["service"].read_curve_axes(generic.page_id)
        self.assertEqual(initial["x_unit"], "eV")

        written = env["service"].write_curve_x(
            generic.page_id,
            [{"curve_id": "main", "x_data": [-2.0, 0.0, 2.0]}],
            "meV",
        )
        self.assertTrue(written["ok"], written)
        params = self.params_of(env, generic.page_id)
        self.assertEqual(params["base_curve"]["x_unit"], "meV")
        self.assertEqual(params["base_curve"]["xlabel"], "Energy (meV)")
        reread = env["service"].read_curve_axes(generic.page_id)
        self.assertEqual(reread["x_unit"], "meV")
        page, context = self.provider_context(env, generic.page_id)
        self.assertEqual(context["xlabel"], "Energy (meV)")
        model = env["plugin"].provider("builtin:generic_curve").compute_render_model(
            page, env["data"], None
        )
        self.assertEqual(model.axes[0].label, "Energy (meV)")

        # 空单位清除单位并同步标签，不被旧 xlabel / source_coord_units 回填
        cleared = env["service"].write_curve_x(
            generic.page_id,
            [{"curve_id": "main", "x_data": [-2.0, 0.0, 2.0]}],
            "",
        )
        self.assertTrue(cleared["ok"], cleared)
        params = self.params_of(env, generic.page_id)
        self.assertEqual(params["base_curve"]["x_unit"], "")
        self.assertEqual(params["base_curve"]["xlabel"], "Energy")
        reread = env["service"].read_curve_axes(generic.page_id)
        self.assertEqual(reread["x_unit"], "")
        _page, context = self.provider_context(env, generic.page_id)
        self.assertEqual(context["xlabel"], "Energy")

        # EDC 新单位同步 xlabel 到渲染/导出上下文
        edc, _home = self.create_edc_single(env)
        edc_params = self.params_of(env, edc.page_id)
        self.assertEqual(edc_params["base_curve"]["xlabel"], "Energy (eV)")
        edc_write = env["service"].write_curve_x(
            edc.page_id,
            [{"curve_id": edc_params["base_curve"]["curve_id"], "x_data": [0.9, 0.1, -0.7]}],
            "meV",
        )
        self.assertTrue(edc_write["ok"], edc_write)
        edc_after = self.params_of(env, edc.page_id)
        self.assertEqual(edc_after["base_curve"]["xlabel"], "Energy (meV)")
        self.assertEqual(edc_after["base_curve"]["x_unit"], "meV")
        edc_read = env["service"].read_curve_axes(edc.page_id)
        self.assertEqual(edc_read["x_unit"], "meV")
        edc_page, edc_context = self.provider_context(env, edc.page_id)
        self.assertEqual(edc_context["xlabel"], "Energy (meV)")
        edc_model = env["plugin"].provider("builtin:edc_curve").compute_render_model(
            edc_page, env["data"], None
        )
        self.assertEqual(edc_model.metadata.get("xlabel"), "Energy (meV)")

        # per_curve：基准定义页面级单位；只写 overlay 且单位不同 → 拒绝
        comparison = self.create_manual_comparison(env, policy="per_curve")
        before = self.params_of(env, comparison.page_id)
        mixed = env["service"].write_curve_x(
            comparison.page_id,
            [{"curve_id": "overlay-1", "x_data": [1.0, 0.0, -1.0]}],
            "meV",
        )
        self.assertFalse(mixed["ok"])
        self.assertEqual(mixed["code"], "invalid_params")
        self.assertEqual(self.params_of(env, comparison.page_id), before)
        same_unit = env["service"].write_curve_x(
            comparison.page_id,
            [{"curve_id": "overlay-1", "x_data": [1.0, 0.0, -1.0]}],
            "eV",
        )
        self.assertTrue(same_unit["ok"], same_unit)
        after_overlay = self.params_of(env, comparison.page_id)
        self.assertEqual(after_overlay["overlay_curves"][0]["xlabel"], "E (eV)")
        self.assertEqual(after_overlay["base_curve"], before["base_curve"])
        base_write = env["service"].write_curve_x(
            comparison.page_id,
            [{"curve_id": "base", "x_data": [1.0, 0.0, -1.0]}],
            "meV",
        )
        self.assertTrue(base_write["ok"], base_write)
        after_base = self.params_of(env, comparison.page_id)
        self.assertEqual(after_base["base_curve"]["xlabel"], "E (meV)")
        self.assertEqual(after_base["base_curve"]["x_unit"], "meV")
        self.assertEqual(after_base["overlay_curves"][0]["xlabel"], "E (eV)")
        self.assertEqual(
            env["service"].read_curve_axes(comparison.page_id)["x_unit"], "meV"
        )
        overlay_new_unit = env["service"].write_curve_x(
            comparison.page_id,
            [{"curve_id": "overlay-2", "x_data": [1.0, 0.0, -1.0]}],
            "meV",
        )
        self.assertTrue(overlay_new_unit["ok"], overlay_new_unit)
        self.assertEqual(
            self.params_of(env, comparison.page_id)["overlay_curves"][1]["xlabel"],
            "E (meV)",
        )
        before_clear = self.params_of(env, comparison.page_id)
        bad_clear = env["service"].write_curve_x(
            comparison.page_id,
            [{"curve_id": "overlay-1", "x_data": [1.0, 0.0, -1.0]}],
            "",
        )
        self.assertFalse(bad_clear["ok"])
        self.assertEqual(bad_clear["code"], "invalid_params")
        self.assertEqual(self.params_of(env, comparison.page_id), before_clear)

        # shared：整页曲线标签/单位一致更新
        shared = self.create_manual_comparison(env, policy="shared")
        shared_write = env["service"].write_curve_x(
            shared.page_id, [{"curve_id": "base", "x_data": [1.0, 0.0, -1.0]}], "meV"
        )
        self.assertTrue(shared_write["ok"], shared_write)
        shared_params = self.params_of(env, shared.page_id)
        self.assertEqual(shared_params["base_curve"]["xlabel"], "E (meV)")
        for index in range(2):
            self.assertEqual(
                shared_params["overlay_curves"][index]["xlabel"], "E (meV)"
            )
            self.assertEqual(
                shared_params["overlay_curves"][index]["x_unit"], "meV"
            )

        # 通用曲线组：共享标签与单位同步，可清空
        group = self.create_generic_curves(env)
        group_write = env["service"].write_curve_x(
            group.page_id, [{"curve_id": "plugin:1", "x_data": [0.5, 1.5, 2.5]}], "meV"
        )
        self.assertTrue(group_write["ok"], group_write)
        group_params = self.params_of(env, group.page_id)
        self.assertEqual(group_params["curves"]["xlabel"], "E (meV)")
        self.assertEqual(group_params["curves"]["x_unit"], "meV")
        self.assertEqual(
            env["service"].read_curve_axes(group.page_id)["x_unit"], "meV"
        )
        group_clear = env["service"].write_curve_x(
            group.page_id, [{"curve_id": "plugin:1", "x_data": [0.5, 1.5, 2.5]}], ""
        )
        self.assertTrue(group_clear["ok"], group_clear)
        group_params = self.params_of(env, group.page_id)
        self.assertEqual(group_params["curves"]["xlabel"], "E")
        self.assertEqual(group_params["curves"]["x_unit"], "")
        self.assertEqual(env["service"].read_curve_axes(group.page_id)["x_unit"], "")

    def test_e_flipped_matches_provider_context_and_renderer(self):
        env = self.boot()
        explicit = self.create_generic_curve(
            env,
            x_axis_key="E",
            xlabel="Energy (eV)",
            x_data=[-1.0, 0.0, 1.0],
            y_data=[1.0, 2.0, 3.0],
        )
        env["workspace"].update_page_params(explicit.page_id, {"e_flipped": True}, recompute=False)
        page, context = self.provider_context(env, explicit.page_id)
        self.assertEqual(context.get("x_axis_key"), "E")
        explicit_read = env["service"].read_curve_axes(explicit.page_id)
        self.assertEqual(explicit_read["x_axis_key"], "E")
        self.assertTrue(explicit_read["e_flipped"])
        self.assertEqual(explicit_read["curves"][0]["x_data"], [-1.0, 0.0, 1.0])
        explicit_model = env["plugin"].provider("builtin:generic_curve").compute_render_model(
            page, env["data"], None
        )
        self.assertTrue(explicit_model.e_flipped)
        np.testing.assert_allclose(explicit_model.axes[0].values, [1.0, 0.0, -1.0])

        no_key = self.create_generic_curve(
            env,
            x_axis_key="",
            xlabel="Energy (eV)",
            x_data=[-1.0, 0.0, 1.0],
            y_data=[1.0, 2.0, 3.0],
        )
        env["workspace"].update_page_params(no_key.page_id, {"e_flipped": True}, recompute=False)
        page_no_key, context_no_key = self.provider_context(env, no_key.page_id)
        self.assertEqual(str(context_no_key.get("x_axis_key") or ""), "")
        no_key_read = env["service"].read_curve_axes(no_key.page_id)
        # 上下文无显式轴键：角色按标签解析为 E；渲染器不镜像，e_flipped 仍为 False。
        self.assertEqual(no_key_read["x_axis_key"], "E")
        self.assertFalse(no_key_read["e_flipped"])
        self.assertEqual(no_key_read["curves"][0]["x_data"], [-1.0, 0.0, 1.0])
        no_key_model = env["plugin"].provider("builtin:generic_curve").compute_render_model(
            page_no_key, env["data"], None
        )
        self.assertFalse(no_key_model.e_flipped)
        np.testing.assert_allclose(no_key_model.axes[0].values, [-1.0, 0.0, 1.0])

        group = self.create_generic_curves(env)
        env["workspace"].update_page_params(group.page_id, {"e_flipped": True}, recompute=False)
        group_page, group_context = self.provider_context(env, group.page_id)
        expected_flip = bool(
            should_flip_1d_x(group_context.get("x_axis_key"), display_e_flip=True)
        )
        self.assertFalse(expected_flip)
        group_read = env["service"].read_curve_axes(group.page_id)
        self.assertEqual(group_read["x_axis_key"], "E")
        self.assertFalse(group_read["e_flipped"])
        group_provider = env["plugin"].provider("builtin:generic_curves")
        controller = group_provider.create_view_controller(
            "view-e-flip", group_page, None, env["context"]
        )
        try:
            line_x = np.asarray(controller._axes.lines[0].get_xdata(), dtype=np.float64)
            np.testing.assert_allclose(line_x, [0.0, 1.0, 2.0])
        finally:
            controller.dispose()

    def test_recomputable_matches_provider_context_all_page_types(self):
        env = self.boot()
        workspace = env["workspace"]

        # ---------------- EDC：冻结横轴与来源 E 不同
        edc, _home = self.create_edc_single(env)
        edc_params = self.params_of(env, edc.page_id)
        source_edc_x = list(edc_params["base_curve"]["x_data"])
        frozen_edc_x = [0.7, 0.0, -0.7]
        mutated = copy.deepcopy(edc_params)
        mutated["base_curve"]["x_data"] = list(frozen_edc_x)
        mutated.pop("time_interval", None)
        rec = workspace.create_page(
            "builtin:edc_curve",
            source_id=env["source_id"],
            params=mutated,
            title="EDC 冻结横轴",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        edc_frozen_id = rec.page_id
        self.assert_consistency(
            env, edc_frozen_id, recomputable=False, expected_x=frozen_edc_x
        )
        self.apply_time_interval(env, edc_frozen_id, "builtin:edc_curve")
        self.assert_consistency(
            env, edc_frozen_id, recomputable=True, expected_x=source_edc_x
        )
        with_time = self.params_of(env, edc_frozen_id)
        no_source = copy.deepcopy(with_time)
        no_source.pop("edc_source", None)
        rec = workspace.create_page(
            "builtin:edc_curve",
            source_id=env["source_id"],
            params=no_source,
            title="EDC 无冻结来源",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        self.assert_consistency(
            env, rec.page_id, recomputable=False, expected_x=frozen_edc_x
        )
        missing_source = copy.deepcopy(with_time)
        missing_source["source_page_id"] = "missing-home"
        rec = workspace.create_page(
            "builtin:edc_curve",
            source_id=env["source_id"],
            params=missing_source,
            title="EDC 来源缺失",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        # 来源页缺失：静态来源可用性条件不成立，服务判为不可重算
        missing_read = env["service"].read_curve_axes(rec.page_id)
        self.assertTrue(missing_read["ok"], missing_read)
        self.assertFalse(missing_read["recomputable"])

        # ---------------- 能级 DOS
        dos, _home = self.create_energy_dos(env)
        dos_params = self.params_of(env, dos.page_id)
        source_dos_x = list(dos_params["base_curve"]["x_data"])
        frozen_dos_x = [1.7, 0.9, 0.1, -0.7, -1.5]
        dos_mutated = copy.deepcopy(dos_params)
        dos_mutated["base_curve"]["x_data"] = list(frozen_dos_x)
        dos_mutated.pop("time_interval", None)
        rec = workspace.create_page(
            "builtin:energy_dos",
            source_id=env["source_id"],
            params=dos_mutated,
            title="DOS 冻结横轴",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        dos_frozen_id = rec.page_id
        self.assert_consistency(
            env, dos_frozen_id, recomputable=False, expected_x=frozen_dos_x
        )
        self.apply_time_interval(env, dos_frozen_id, "builtin:energy_dos")
        self.assert_consistency(
            env, dos_frozen_id, recomputable=True, expected_x=source_dos_x
        )
        dos_with_time = self.params_of(env, dos_frozen_id)
        cleared_params = copy.deepcopy(dos_with_time)
        cleared_params["source_params"] = None
        rec = workspace.create_page(
            "builtin:energy_dos",
            source_id=env["source_id"],
            params=cleared_params,
            title="DOS 无来源参数",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        self.assert_consistency(
            env, rec.page_id, recomputable=False, expected_x=frozen_dos_x
        )
        bad_kind_params = copy.deepcopy(dos_with_time)
        bad_kind_params["source_page_kind"] = "bogus-kind"
        rec = workspace.create_page(
            "builtin:energy_dos",
            source_id=env["source_id"],
            params=bad_kind_params,
            title="DOS 来源类型无效",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        self.assert_consistency(
            env, rec.page_id, recomputable=False, expected_x=frozen_dos_x
        )

        # ---------------- 比较页
        comparison, _home = self.create_edc_comparison(env)
        cmp_params = self.params_of(env, comparison.page_id)
        source_cmp_x = list(cmp_params["base_curve"]["x_data"])
        frozen_cmp_x = [0.7, 0.0, -0.7]
        cmp_mutated = copy.deepcopy(cmp_params)
        cmp_mutated["base_curve"]["x_data"] = list(frozen_cmp_x)
        for overlay in cmp_mutated.get("overlay_curves") or []:
            overlay["x_data"] = list(frozen_cmp_x)
        cmp_mutated.pop("time_interval", None)
        rec = workspace.create_page(
            "builtin:curve_comparison_1d",
            source_id=env["source_id"],
            params=cmp_mutated,
            title="比较 冻结横轴",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        cmp_frozen_id = rec.page_id
        self.assert_consistency(
            env, cmp_frozen_id, recomputable=False, expected_x=frozen_cmp_x
        )
        self.apply_time_interval(env, cmp_frozen_id, "builtin:curve_comparison_1d")
        self.assert_consistency(
            env, cmp_frozen_id, recomputable=True, expected_x=source_cmp_x
        )

        # ---------------- 对数页
        log_receipt = env["plugin"].runtime.apply_log_curve(
            comparison.page_id, open_view=False, activate=False
        )
        self.assertTrue(log_receipt.ok, log_receipt.message)
        log_params = self.params_of(env, log_receipt.page_id)
        source_log_x = list(log_params["base_curve"]["x_data"])
        log_mutated = copy.deepcopy(log_params)
        log_mutated["base_curve"]["x_data"] = list(frozen_cmp_x)
        for overlay in log_mutated.get("overlay_curves") or []:
            overlay["x_data"] = list(frozen_cmp_x)
        log_mutated.pop("time_interval", None)
        rec = workspace.create_page(
            "builtin:log_curve",
            source_id=env["source_id"],
            params=log_mutated,
            title="对数 冻结横轴",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        log_frozen_id = rec.page_id
        self.assert_consistency(
            env, log_frozen_id, recomputable=False, expected_x=frozen_cmp_x
        )
        self.apply_time_interval(env, log_frozen_id, "builtin:log_curve")
        self.assert_consistency(
            env, log_frozen_id, recomputable=True, expected_x=source_log_x
        )

        # ---------------- 通用单曲线（携带冻结 EDC 来源）
        generic_params = {
            "base_curve": copy.deepcopy(edc_params["base_curve"]),
            "edc_source": copy.deepcopy(edc_params["edc_source"]),
            "curve_metadata": copy.deepcopy(edc_params["curve_metadata"]),
            "source_page_id": edc_params.get("source_page_id"),
        }
        generic_params["base_curve"]["x_data"] = list(frozen_edc_x)
        generic_params.pop("time_interval", None)
        rec = workspace.create_page(
            "builtin:generic_curve",
            source_id=env["source_id"],
            params=generic_params,
            title="通用 EDC 冻结横轴",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        generic_frozen_id = rec.page_id
        self.assert_consistency(
            env, generic_frozen_id, recomputable=False, expected_x=frozen_edc_x
        )
        self.apply_time_interval(env, generic_frozen_id, "builtin:generic_curve")
        self.assert_consistency(
            env, generic_frozen_id, recomputable=True, expected_x=source_edc_x
        )
        generic_with_time = self.params_of(env, generic_frozen_id)
        generic_missing = copy.deepcopy(generic_with_time)
        generic_missing["source_page_id"] = "missing-home"
        rec = workspace.create_page(
            "builtin:generic_curve",
            source_id=env["source_id"],
            params=generic_missing,
            title="通用 EDC 来源缺失",
            open_view=False,
        )
        self.assertTrue(rec.ok, rec.message)
        # generic_curve 无独立 source_page 静态门槛：以提供者上下文实际重算结果为准
        self.assert_consistency(
            env, rec.page_id, recomputable=True, expected_x=source_edc_x
        )

        # ---------------- 通用曲线组（恒不可重算）
        group = self.create_generic_curves(env)
        self.assert_consistency(
            env, group.page_id, recomputable=False, expected_x=[0.0, 1.0, 2.0]
        )

        # ---------------- 切片内强度积分（只读；上下文跟随来源扫描轴）
        slice_page, _home = self.create_slice_dos(env)
        measured = copy.deepcopy(self.params_of(env, slice_page.page_id)["measured_scan"])
        measured["x"] = [0.0, 5.0, 15.0, 30.0]
        workspace.update_page_params(
            slice_page.page_id, {"measured_scan": measured}, recompute=True
        )
        self.assert_consistency(
            env,
            slice_page.page_id,
            recomputable=True,
            expected_x=[0.0, 10.0, 25.0, 60.0],
        )

    def test_malformed_params_read_and_write_error_paths(self):
        env = self.boot()
        service = env["service"]

        generic = self.create_generic_curve(env)
        valid_params = self.params_of(env, generic.page_id)
        bad_bases = [
            {"x_data": "abc", "y_data": [1.0, 2.0]},
            {"x_data": [[0.0, 1.0], [2.0]], "y_data": [1.0, 2.0]},
            {"x_data": [0.0] * (MAX_POINTS + 1), "y_data": [0.0] * (MAX_POINTS + 1)},
            {"y_data": [1.0, 2.0]},
            "not-a-mapping",
            None,
        ]
        write_item = [{"curve_id": "main", "x_data": [-1.0, 0.0, 1.0]}]
        for bad in bad_bases:
            env["workspace"].update_page_params(
                generic.page_id, {"base_curve": bad}, recompute=False
            )
            before = self.params_of(env, generic.page_id)
            read = service.read_curve_axes(generic.page_id)
            self.assertFalse(read["ok"], bad)
            write = service.write_curve_x(generic.page_id, write_item, "eV")
            self.assertFalse(write["ok"])
            self.assertEqual(self.params_of(env, generic.page_id), before)
        env["workspace"].update_page_params(
            generic.page_id,
            {"base_curve": valid_params["base_curve"]},
            recompute=False,
        )

        bad_curves_cases = [
            ("not-a-list", "invalid_params"),
            ([{"curve_id": "main", "x_data": "abc"}], "invalid_params"),
            ([{"curve_id": "main", "x_data": [[0.0, 1.0], [2.0]]}], "invalid_params"),
            ([{"curve_id": "main", "x_data": [0.0] * (MAX_POINTS + 1)}], "invalid_params"),
            ([{"curve_id": "main"}], "invalid_params"),
            ([{"curve_id": "main", "x_data": [0.0, 1.0, 2.0, 3.0]}], "length_mismatch"),
        ]
        for bad_curves, expected_code in bad_curves_cases:
            before = self.params_of(env, generic.page_id)
            res = service.write_curve_x(generic.page_id, bad_curves, "eV")
            self.assertFalse(res["ok"], bad_curves)
            self.assertEqual(res["code"], expected_code)
            self.assertEqual(self.params_of(env, generic.page_id), before)

        comparison = self.create_manual_comparison(env, policy="per_curve")
        cmp_before = self.params_of(env, comparison.page_id)
        env["workspace"].update_page_params(
            comparison.page_id, {"base_curve": "bad"}, recompute=False
        )
        self.assertFalse(service.read_curve_axes(comparison.page_id)["ok"])
        self.assertFalse(
            service.write_curve_x(
                comparison.page_id,
                [{"curve_id": "base", "x_data": [1.0, 0.0, -1.0]}],
                "eV",
            )["ok"]
        )
        env["workspace"].update_page_params(
            comparison.page_id,
            {"base_curve": cmp_before["base_curve"], "overlay_curves": [["bad"]]},
            recompute=False,
        )
        self.assertFalse(service.read_curve_axes(comparison.page_id)["ok"])
        self.assertFalse(
            service.write_curve_x(
                comparison.page_id,
                [{"curve_id": "base", "x_data": [1.0, 0.0, -1.0]}],
                "eV",
            )["ok"]
        )

        group = self.create_generic_curves(env)
        group_before = self.params_of(env, group.page_id)
        bad_spec = copy.deepcopy(group_before["curves"])
        bad_spec["series"] = [
            {"label": "A", "x_data": [0.0, 1.0], "y_data": [1.0, 2.0]},
            "bad",
        ]
        env["workspace"].update_page_params(
            group.page_id, {"curves": bad_spec}, recompute=False
        )
        self.assertFalse(service.read_curve_axes(group.page_id)["ok"])
        self.assertFalse(
            service.write_curve_x(
                group.page_id,
                [{"curve_id": "plugin:1", "x_data": [1.0, 2.0]}],
                "eV",
            )["ok"]
        )
        missing_spec = copy.deepcopy(group_before["curves"])
        missing_spec.pop("series", None)
        env["workspace"].update_page_params(
            group.page_id, {"curves": missing_spec}, recompute=False
        )
        self.assertFalse(service.read_curve_axes(group.page_id)["ok"])
        env["workspace"].update_page_params(
            group.page_id, {"curves": group_before["curves"]}, recompute=False
        )
        self.assertTrue(service.read_curve_axes(group.page_id)["ok"])


if __name__ == "__main__":
    unittest.main()
