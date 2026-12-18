# -*- coding: utf-8 -*-
"""2.0 画布体数据事件：入场 / 过渡 / 双视图迁移与 v1 抽样语义对照（真实内核、离屏）。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.builtin.canvas import volume_events as volume_events_module
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.core.crop_model import diff_samples_masks, retained_samples_mask
from bandscope.processing.volume_intro import (
    display_positions,
    intro_world_positions,
    sample_intro_targets,
    shifted_origin,
)
from bandscope.processing import display_transfer
from bandscope.kernel.lifecycle import KernelRuntime

PLUGIN_ID = "probe.volume_events_recorder"
SHAPE_4D = (6, 5, 7, 3)
SHAPE = SHAPE_4D[:3]
SAMPLE_COUNT = 60000
INTRO_SEED = 20240607
MIGRATION_SEED = 4000000007
FULL_BOUNDS = (0, SHAPE[0] - 1, 0, SHAPE[1] - 1, 0, SHAPE[2] - 1)
CROP_BOUNDS = (1, 4, 1, 3, 1, 5)
CROP_PARAMS = {
    "crop_regions": [
        {
            "view": "3d",
            "axes": ("X", "Y", "E"),
            "bounds": (1.0, 4.0, 1.0, 3.0, 1.0, 5.0),
            "operation": "crop",
        }
    ]
}
ERASE_REGION = {
    "view": "3d",
    "axes": ("X", "Y", "E"),
    "bounds": (2.0, 3.0, 2.0, 3.0, 2.0, 3.0),
    "operation": "erase",
}


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _write_synthetic_4d(path: Path, shape=SHAPE_4D) -> Path:
    nx, ny, ne, nt = (int(value) for value in shape)
    base = (
        np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.7 + 1.0
    ).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 3.0 * float(frame)
    np.savez(
        str(path),
        sample=data,
        kx=np.arange(nx, dtype=np.float64),
        ky=np.arange(ny, dtype=np.float64),
        E=np.arange(ne, dtype=np.float64),
        time=np.arange(nt, dtype=np.float64),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        kx_unit=np.asarray(["index"]),
        ky_unit=np.asarray(["index"]),
        E_unit=np.asarray(["index"]),
        time_unit=np.asarray(["index"]),
    )
    return path


def _v1_level_info(values) -> dict:
    array = np.asarray(values, dtype=np.float64)
    finite = array[np.isfinite(array)]
    if finite.size:
        data_min, data_max = float(np.min(finite)), float(np.max(finite))
    else:
        data_min, data_max = 0.0, 1.0
    return display_transfer.level_info((data_min, data_max), (0.0, 50.0, 100.0))


def _frame(shape):
    origin = []
    spacing = []
    for axis, size in enumerate(shape):
        if int(size) > 1:
            origin.append(-0.5)
            spacing.append(1.0 / float(int(size) - 1))
        else:
            origin.append(0.0)
            spacing.append(1.0 / float(max(int(SHAPE[axis]) - 1, 1)))
    return tuple(origin), tuple(spacing)


class _Recorder(BandScopePlugin):
    def __init__(self, bucket) -> None:
        self.bucket = bucket

    def activate(self, ctx) -> None:
        for topic in (
            "canvas.volume_loaded",
            "canvas.volume_transition",
            "canvas.volume_migration",
        ):
            ctx.subscribe(
                topic, lambda payload, t=topic: self.bucket.append((t, dict(payload)))
            )


class CanvasVolumeEventTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-volume-events-")
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        data_root = base / "runtime" / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(base / "derived")}), encoding="utf-8"
        )
        self.runtime = KernelRuntime(data_root=data_root)
        receipt = self.runtime.boot()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.addCleanup(self.runtime.shutdown)
        self.events = []
        self.runtime.activate_plugin_object(
            _Recorder(self.events), plugin_id=PLUGIN_ID
        )
        self.npz = _write_synthetic_4d(base / "synthetic.npz")
        self.shell = self.runtime.services.lookup("core.shell")
        self.workspace = self.runtime.services.lookup("core.workspace")
        self.canvas = self.runtime.services.lookup("core.canvas")
        self.source_id = self._load_source(self.npz)

    def _load_source(self, path: Path) -> str:
        # 本用例自己建页并逐条断言体积事件，因此显式关闭「加载后自动建主页」
        # （第 3 阶段起 shell 命令默认 auto_open=True，会在用例体之前多发一次 intro 事件）。
        receipt = self.shell.execute_command(
            "builtin.data.load_source",
            path=str(path),
            display_name="合成 4D",
            auto_open=False,
        )
        self.assertTrue(receipt.ok, receipt)
        result = receipt.result
        self.assertTrue(result.ok, result)
        return str(result.source_id)

    def _create_home(self, *, title="主页", parent_page_id=None, params=None):
        receipt = self.workspace.create_page(
            "builtin:home",
            source_id=self.source_id,
            parent_page_id=parent_page_id,
            params=dict(params or {}),
            title=title,
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return receipt

    def _event(self, topic, kind=None, view_id=None):
        matches = [
            payload
            for event_topic, payload in self.events
            if event_topic == topic and (kind is None or payload.get("kind") == kind)
            and (view_id is None or payload.get("view_id") == view_id)
        ]
        self.assertTrue(matches, (topic, kind, view_id, self.events))
        return matches[-1]

    def _assert_common_payload(self, payload, *, view_id, kind, page_id, title):
        self.assertEqual(payload["view_id"], view_id)
        self.assertEqual(payload["kind"], kind)
        self.assertEqual(payload["page_id"], page_id)
        self.assertEqual(payload["page_title"], title)
        self.assertEqual(payload["source_id"], self.source_id)
        self.assertTrue(payload["source_token"])
        targets = np.asarray(payload["targets"])
        weights = np.asarray(payload["weights"])
        self.assertEqual(targets.ndim, 2)
        self.assertEqual(targets.shape[1], 3)
        self.assertGreater(targets.shape[0], 0)
        self.assertLessEqual(targets.shape[0], 200000)
        self.assertEqual(weights.shape, (targets.shape[0],))
        self.assertTrue(np.all(np.isfinite(targets)))
        self.assertTrue(np.all(np.isfinite(weights)))
        self.assertEqual(len(payload["shape"]), 3)
        self.assertEqual(len(payload["full_shape"]), 3)
        self.assertEqual(len(payload["origin"]), 3)
        self.assertEqual(len(payload["spacing"]), 3)
        self.assertTrue(all(float(v) > 0.0 for v in payload["spacing"]))
        return targets, weights

    # ------------------------------------------------------------------
    def test_intro_and_transition_match_v1_sampling_oracle(self):
        page = self._create_home()
        attached = self.canvas._views[page.view_id]
        surface = attached.surface
        self.assertFalse(getattr(surface, "native_backend", False))
        initial = surface.geometry.snapshot
        self.assertIsNotNone(initial)
        old_data = np.asarray(initial.array)
        self.assertEqual(old_data.shape, SHAPE)

        self.assertEqual(len(self.events), 1, [(t, p.get("kind")) for t, p in self.events])
        intro = self._event("canvas.volume_loaded", "intro", page.view_id)
        targets, weights = self._assert_common_payload(
            intro, view_id=page.view_id, kind="intro", page_id=page.page_id, title="主页"
        )
        self.assertEqual(intro["shape"], list(SHAPE))
        self.assertEqual(intro["full_shape"], list(SHAPE))
        self.assertEqual(intro["origin"], [-0.5, -0.5, -0.5])
        np.testing.assert_allclose(
            intro["spacing"], [1.0 / 5.0, 1.0 / 4.0, 1.0 / 6.0], rtol=0, atol=1e-12
        )
        level_info = _v1_level_info(old_data)
        expected_flat, expected_weights = sample_intro_targets(
            old_data, level_info, count=SAMPLE_COUNT, seed=INTRO_SEED
        )
        expected_targets = intro_world_positions(
            expected_flat,
            old_data.shape,
            origin=tuple(intro["origin"]),
            spacing=tuple(intro["spacing"]),
        )
        np.testing.assert_allclose(targets, expected_targets, rtol=0, atol=1e-5)
        np.testing.assert_allclose(weights, expected_weights, rtol=0, atol=1e-6)

        # 显示参数刷新不改变体素集合：不得重复发布，也不得重新抽样。
        self.events.clear()
        with mock.patch.object(
            volume_events_module,
            "sample_intro_targets",
            side_effect=AssertionError("显示刷新不应触发抽样"),
        ):
            updated = self.workspace.update_page_params(
                page.page_id, {"colormap": "viridis"}, recompute=True
            )
            self.assertTrue(updated.ok, updated.message)
            self.canvas.refresh_view(page.view_id)
        self.assertEqual(self.events, [])

        # 裁剪：旧网格被去掉的体素 -> exit，按 v1 差集掩码与种子抽样。
        updated = self.workspace.update_page_params(
            page.page_id, dict(CROP_PARAMS), recompute=True
        )
        self.assertTrue(updated.ok, updated.message)
        self.assertEqual(
            [(t, p["kind"]) for t, p in self.events],
            [("canvas.volume_transition", "exit")],
        )
        new_snapshot = self.canvas._views[page.view_id].surface.geometry.snapshot
        new_data = np.asarray(new_snapshot.array)
        self.assertEqual(tuple(new_data.shape), (4, 3, 5))
        exit_payload = self._event(
            "canvas.volume_transition", "exit", page.view_id
        )
        exit_targets, exit_weights = self._assert_common_payload(
            exit_payload,
            view_id=page.view_id,
            kind="exit",
            page_id=page.page_id,
            title="主页",
        )
        old_context = {
            "view": "3d",
            "data": old_data,
            "full_shape": SHAPE,
            "data_bounds": FULL_BOUNDS,
        }
        new_context = {
            "view": "3d",
            "data": new_data,
            "full_shape": SHAPE,
            "data_bounds": CROP_BOUNDS,
        }
        diff = diff_samples_masks(old_context, new_context)
        self.assertTrue(diff["has_removed"])
        self.assertFalse(diff["has_added"])
        new_level_info = _v1_level_info(new_data)
        expected_flat, expected_weights = sample_intro_targets(
            old_data,
            new_level_info,
            count=SAMPLE_COUNT,
            seed=INTRO_SEED + 1,
            restrict=diff["removed_in_old"],
        )
        new_origin, new_spacing = _frame(new_data.shape)
        start = tuple(
            CROP_BOUNDS[2 * axis] - FULL_BOUNDS[2 * axis] for axis in range(3)
        )
        origin_full = shifted_origin(new_origin, start, new_spacing)
        expected_targets = intro_world_positions(
            expected_flat, old_data.shape, origin=origin_full, spacing=new_spacing
        )
        self.assertEqual(exit_payload["shape"], list(old_data.shape))
        self.assertEqual(exit_payload["full_shape"], list(SHAPE))
        np.testing.assert_allclose(
            exit_payload["spacing"], new_spacing, rtol=0, atol=1e-12
        )
        np.testing.assert_allclose(
            exit_payload["origin"], origin_full, rtol=0, atol=1e-12
        )
        np.testing.assert_allclose(exit_targets, expected_targets, rtol=0, atol=1e-5)
        np.testing.assert_allclose(exit_weights, expected_weights, rtol=0, atol=1e-6)

        # 置空（erase）在裁剪后的同一网格里挖洞 -> 再次 exit。
        self.events.clear()
        updated = self.workspace.update_page_params(
            page.page_id,
            {"crop_regions": list(CROP_PARAMS["crop_regions"]) + [dict(ERASE_REGION)]},
            recompute=True,
        )
        self.assertTrue(updated.ok, updated.message)
        self.assertEqual(
            [(t, p["kind"]) for t, p in self.events],
            [("canvas.volume_transition", "exit")],
        )
        erased_snapshot = self.canvas._views[page.view_id].surface.geometry.snapshot
        erased_data = np.asarray(erased_snapshot.array)
        erased_context = {
            "view": "3d",
            "data": erased_data,
            "full_shape": SHAPE,
            "data_bounds": CROP_BOUNDS,
        }
        diff_erase = diff_samples_masks(new_context, erased_context)
        self.assertTrue(diff_erase["has_removed"])
        self.assertFalse(diff_erase["has_added"])
        erase_level_info = _v1_level_info(erased_data)
        expected_flat, expected_weights = sample_intro_targets(
            new_data,
            erase_level_info,
            count=SAMPLE_COUNT,
            seed=INTRO_SEED + 1,
            restrict=diff_erase["removed_in_old"],
        )
        expected_targets = intro_world_positions(
            expected_flat,
            new_data.shape,
            origin=new_origin,
            spacing=new_spacing,
        )
        erase_payload = self._event("canvas.volume_transition", "exit", page.view_id)
        np.testing.assert_allclose(
            erase_payload["targets"], expected_targets, rtol=0, atol=1e-5
        )
        np.testing.assert_allclose(
            erase_payload["weights"], expected_weights, rtol=0, atol=1e-6
        )

        # 移除裁剪：新出现的体素 -> enter，按 seed+2 抽样新页数据。
        self.events.clear()
        updated = self.workspace.update_page_params(
            page.page_id, {"crop_regions": []}, recompute=True
        )
        self.assertTrue(updated.ok, updated.message)
        self.assertEqual(
            [(t, p["kind"]) for t, p in self.events],
            [("canvas.volume_transition", "enter")],
        )
        uncropped_snapshot = self.canvas._views[page.view_id].surface.geometry.snapshot
        uncropped_data = np.asarray(uncropped_snapshot.array)
        final_context = {
            "view": "3d",
            "data": uncropped_data,
            "full_shape": SHAPE,
            "data_bounds": FULL_BOUNDS,
        }
        diff_enter = diff_samples_masks(erased_context, final_context)
        self.assertTrue(diff_enter["has_added"])
        self.assertFalse(diff_enter["has_removed"])
        final_level_info = _v1_level_info(uncropped_data)
        expected_flat, expected_weights = sample_intro_targets(
            uncropped_data,
            final_level_info,
            count=SAMPLE_COUNT,
            seed=INTRO_SEED + 2,
            restrict=diff_enter["added_in_new"],
        )
        final_origin, final_spacing = _frame(uncropped_data.shape)
        expected_targets = intro_world_positions(
            expected_flat,
            uncropped_data.shape,
            origin=final_origin,
            spacing=final_spacing,
        )
        enter_payload = self._event("canvas.volume_transition", "enter", page.view_id)
        self.assertEqual(enter_payload["shape"], list(SHAPE))
        np.testing.assert_allclose(
            enter_payload["spacing"], final_spacing, rtol=0, atol=1e-12
        )
        np.testing.assert_allclose(
            enter_payload["origin"], final_origin, rtol=0, atol=1e-12
        )
        np.testing.assert_allclose(
            enter_payload["targets"], expected_targets, rtol=0, atol=1e-5
        )
        np.testing.assert_allclose(
            enter_payload["weights"], expected_weights, rtol=0, atol=1e-6
        )

    def test_two_dimensional_page_never_publishes_volume_events(self):
        self.events.clear()
        receipt = self.workspace.create_page(
            "builtin:axis_integral",
            source_id=self.source_id,
            params={},
            title="二维切片",
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIn(receipt.view_id, self.canvas.attached_views())
        self.assertEqual(self.events, [])

    def test_sampling_failure_never_breaks_render_path(self):
        with mock.patch.object(
            volume_events_module,
            "sample_intro_targets",
            side_effect=RuntimeError("sampling boom"),
        ):
            page = self._create_home(title="失败隔离")
        attached = self.canvas._views[page.view_id]
        self.assertIsNone(attached.render_error)
        self.assertEqual(tuple(attached.surface.geometry.shape), SHAPE)
        self.assertEqual(self.events, [])

    def test_page_already_open_focuses_existing_view_without_second_binding(self):
        """G1-029：同一页面最多绑定一个视图；重复拖入只聚焦已有视图。

        1.x 的 ``view_for_page`` / ``open_view_for_page`` 就是这个不变量，第 3 阶段已恢复。
        因此「同一页面同时挂在两个视图上并触发 migrate_out / migrate_in」这条路径在宿主里
        已不存在；体数据迁移仍由 ``test_crop_child_migration_uses_retained_mask_in_both_grids``
        用派生裁剪子页覆盖。
        """
        page = self._create_home(title="迁移页")
        self._event("canvas.volume_loaded", "intro", page.view_id)
        self.events.clear()
        empty = self.workspace.open_empty_view(activate=False)
        self.assertTrue(empty.ok, empty.message)
        attached = self.workspace.attach_page_to_view(
            empty.view_id, page.page_id, activate=True
        )
        self.assertTrue(attached.ok, attached.message)
        bound = [
            view
            for view in self.workspace.list_views()
            if str(getattr(view, "page_id", "") or "") == str(page.page_id)
        ]
        self.assertEqual(len(bound), 1)
        self.assertEqual(str(bound[0].view_id), str(page.view_id))
        self.assertIn(str(page.view_id), [str(v) for v in self.canvas.attached_views()])
        self.assertNotIn(str(empty.view_id), [str(v) for v in self.canvas.attached_views()])
        self.assertEqual(self.events, [])

    def test_crop_child_migration_payloads_keep_distinct_tokens_and_flow_invariants(self):
        """同一来源页派生的裁剪子页迁移：成对载荷仍满足 token / flow 不变量。

        原同页双视图迁移用例在「一页一视图」不变量确立后改为聚焦断言；
        这里在合法迁移路径（裁剪子页在第二个视图打开）上恢复被删掉的覆盖。
        """
        source_page = self._create_home(title="来源页")
        self._event("canvas.volume_loaded", "intro", source_page.view_id)
        self.events.clear()
        child = self._create_home(
            title="裁剪子页",
            parent_page_id=source_page.page_id,
            params=CROP_PARAMS,
        )
        migration_events = [
            payload for topic, payload in self.events if topic == "canvas.volume_migration"
        ]
        self.assertEqual([p["kind"] for p in migration_events], ["migrate_out", "migrate_in"])
        self.assertNotIn("canvas.volume_loaded", [topic for topic, _ in self.events])
        out_payload, in_payload = migration_events
        self._assert_common_payload(
            out_payload,
            view_id=source_page.view_id,
            kind="migrate_out",
            page_id=source_page.page_id,
            title="来源页",
        )
        self._assert_common_payload(
            in_payload,
            view_id=child.view_id,
            kind="migrate_in",
            page_id=child.page_id,
            title="裁剪子页",
        )
        self.assertNotEqual(out_payload["source_token"], in_payload["source_token"])
        self.assertEqual(out_payload["flow_phase"], [0.0, 0.55])
        self.assertEqual(in_payload["flow_phase"], [0.12, 0.92])
        for payload in (out_payload, in_payload):
            direction = np.asarray(payload["flow_direction"], dtype=np.float64)
            self.assertEqual(direction.shape, (3,))
            self.assertTrue(np.all(np.isfinite(direction)))
            self.assertAlmostEqual(float(np.linalg.norm(direction)), 1.0, places=6)
            self.assertGreater(float(payload["flow_distance"]), 0.0)

    def test_crop_child_migration_uses_retained_mask_in_both_grids(self):
        source_page = self._create_home(title="来源页")
        self._event("canvas.volume_loaded", "intro", source_page.view_id)
        old_data = np.asarray(
            self.canvas._views[source_page.view_id].surface.geometry.snapshot.array
        )
        self.events.clear()
        child = self._create_home(
            title="裁剪子页",
            parent_page_id=source_page.page_id,
            params=CROP_PARAMS,
        )
        self.assertNotEqual(child.view_id, source_page.view_id)
        migration_events = [
            payload for topic, payload in self.events if topic == "canvas.volume_migration"
        ]
        self.assertEqual([p["kind"] for p in migration_events], ["migrate_out", "migrate_in"])
        self.assertNotIn("canvas.volume_loaded", [topic for topic, _ in self.events])
        out_payload, in_payload = migration_events
        child_data = np.asarray(
            self.canvas._views[child.view_id].surface.geometry.snapshot.array
        )
        self.assertEqual(tuple(child_data.shape), (4, 3, 5))
        source_context = {
            "view": "3d",
            "data": old_data,
            "full_shape": SHAPE,
            "data_bounds": FULL_BOUNDS,
        }
        child_context = {
            "view": "3d",
            "data": child_data,
            "full_shape": SHAPE,
            "data_bounds": CROP_BOUNDS,
        }
        mask = retained_samples_mask(source_context, child_context)
        source_level = _v1_level_info(old_data)
        target_level = _v1_level_info(child_data)
        flat, expected_out_weights = sample_intro_targets(
            old_data, source_level, count=SAMPLE_COUNT, seed=MIGRATION_SEED, restrict=mask
        )
        self.assertGreater(flat.size, 0)
        ny, nz = old_data.shape[1], old_data.shape[2]
        ix = flat // (ny * nz)
        iy = (flat // nz) % ny
        iz = flat % nz
        fx = ix + FULL_BOUNDS[0] - CROP_BOUNDS[0]
        fy = iy + FULL_BOUNDS[2] - CROP_BOUNDS[2]
        fz = iz + FULL_BOUNDS[4] - CROP_BOUNDS[4]
        inside = (
            (fx >= 0) & (fx < child_data.shape[0])
            & (fy >= 0) & (fy < child_data.shape[1])
            & (fz >= 0) & (fz < child_data.shape[2])
        )
        flat = flat[inside]
        expected_out_weights = expected_out_weights[inside]
        fx, fy, fz = fx[inside], fy[inside], fz[inside]
        values_in = child_data[fx, fy, fz]
        finite = np.isfinite(values_in)
        flat, expected_out_weights = flat[finite], expected_out_weights[finite]
        fx, fy, fz, values_in = fx[finite], fy[finite], fz[finite], values_in[finite]
        expected_in_weights = np.asarray(
            display_positions(values_in, target_level), dtype=np.float32
        )
        flat_in = (fx * child_data.shape[1] + fy) * child_data.shape[2] + fz
        source_origin, source_spacing = _frame(old_data.shape)
        target_origin, target_spacing = _frame(child_data.shape)
        expected_out_targets = intro_world_positions(
            flat, old_data.shape, origin=source_origin, spacing=source_spacing
        )
        expected_in_targets = intro_world_positions(
            flat_in, child_data.shape, origin=target_origin, spacing=target_spacing
        )
        np.testing.assert_allclose(
            out_payload["targets"], expected_out_targets, rtol=0, atol=1e-5
        )
        np.testing.assert_allclose(
            out_payload["weights"], expected_out_weights, rtol=0, atol=1e-6
        )
        np.testing.assert_allclose(
            in_payload["targets"], expected_in_targets, rtol=0, atol=1e-5
        )
        np.testing.assert_allclose(
            in_payload["weights"], expected_in_weights, rtol=0, atol=1e-6
        )
        self.assertEqual(out_payload["shape"], list(old_data.shape))
        self.assertEqual(in_payload["shape"], list(child_data.shape))
        self.assertEqual(out_payload["full_shape"], list(SHAPE))
        self.assertEqual(in_payload["full_shape"], list(SHAPE))
        np.testing.assert_allclose(
            in_payload["spacing"], target_spacing, rtol=0, atol=1e-12
        )
        np.testing.assert_allclose(
            in_payload["origin"], target_origin, rtol=0, atol=1e-12
        )

    def test_point_count_constants_match_v1_clamp(self):
        self.assertEqual(volume_events_module.MIN_INTRO_POINTS, 256)
        self.assertEqual(volume_events_module.MAX_INTRO_POINTS, 200000)
        self.assertEqual(volume_events_module._clamp_points(1), 256)
        self.assertEqual(volume_events_module._clamp_points(10_000_000), 200000)
        self.assertEqual(volume_events_module.INTRO_SAMPLE_SEED, 20240607)
        self.assertEqual(volume_events_module.MIGRATION_OUT_PHASE, (0.0, 0.55))
        self.assertEqual(volume_events_module.MIGRATION_IN_PHASE, (0.12, 0.92))


if __name__ == "__main__":
    unittest.main()
