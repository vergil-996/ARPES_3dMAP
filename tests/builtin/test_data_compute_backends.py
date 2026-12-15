"""R4 compute_backends decoupling tests (no rendering dependency; numeric parity)."""
from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

import numpy as np
from scipy.ndimage import rotate as scipy_rotate

from bandscope.contracts.compute import DEFAULT_RESOURCE_BUDGET, ResourceBudget
from bandscope.processing.compute_backends import (
    ArrayLRUCache,
    BackendManager,
    ComputeJob,
    ComputeResult,
    CpuComputeBackend,
    recommended_host_cache_budget,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPUTE_BACKENDS = REPO_ROOT / "bandscope" / "processing" / "compute_backends.py"


class ComputeBackendsDecouplingTests(unittest.TestCase):
    def test_source_has_no_rendering_dependency_and_uses_contract_budget(self):
        source = COMPUTE_BACKENDS.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertFalse(
            any(module.startswith("bandscope.rendering") for module in imported),
            f"compute_backends 仍然反向依赖渲染层：{sorted(imported)}",
        )
        self.assertIn("bandscope.contracts.compute", imported)

    def test_fresh_import_does_not_pull_rendering_or_qt(self):
        code = (
            "import sys\n"
            "import bandscope.processing.compute_backends as cb\n"
            "bad = sorted(name for name in sys.modules "
            "if name.startswith('bandscope.rendering') or name.startswith('PyQt5'))\n"
            "assert not bad, bad\n"
            "assert hasattr(cb, 'ComputeJob') and hasattr(cb, 'ComputeResult')\n"
            "print('clean')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("clean", result.stdout)

    def test_local_job_and_result_types_and_numeric_parity(self):
        raw = np.arange(6 * 5 * 4 * 3, dtype=np.float32).reshape(6, 5, 4, 3)
        cpu = CpuComputeBackend(max_workers=2)
        result = cpu.execute(
            ComputeJob(
                "prepare_axis_prefix",
                {"raw_data": raw, "t_low": 1, "t_up": 1, "angle": 0.0, "axis": 1},
            )
        )
        self.assertIsInstance(result, ComputeResult)
        self.assertEqual(result.backend, "CPU")
        self.assertIsInstance(result.metadata, dict)
        np.testing.assert_array_equal(result.value["volume"], raw[..., 1])
        np.testing.assert_array_equal(
            result.value["prefix"], np.cumsum(raw[..., 1], axis=1, dtype=np.float32)
        )

        interval = cpu.execute(
            ComputeJob(
                "prepare_volume",
                {"raw_data": raw, "t_low": 0, "t_up": 1, "angle": 0.0},
            )
        )
        expected_interval = np.sum(raw[..., 0:2], axis=3, dtype=np.float32)
        np.testing.assert_array_equal(interval.value, expected_interval)
        self.assertTrue(interval.value.flags.f_contiguous)

        volume3d = np.arange(4 * 5 * 6, dtype=np.float32).reshape(4, 5, 6)
        summed = cpu.execute(
            ComputeJob("axis_range_sum", {"data": volume3d, "axis": 2, "low": 1, "up": 3})
        )
        np.testing.assert_array_equal(
            summed.value, np.sum(volume3d[:, :, 1:4], axis=2, dtype=np.float32)
        )

        coordinates = np.linspace(1.0, -1.0, 6)
        derivative = cpu.execute(
            ComputeJob(
                "second_derivative",
                {"data": volume3d, "axis": 2, "coordinates": coordinates, "threshold": 0.5},
            )
        )
        first = np.gradient(volume3d, coordinates, axis=2, edge_order=2)
        expected = -np.gradient(first, coordinates, axis=2, edge_order=2)
        expected[expected < 0.5] = 0
        np.testing.assert_allclose(derivative.value, expected.astype(np.float32), rtol=0, atol=0)

        downsampled = cpu.execute(
            ComputeJob("preview_downsample", {"data": np.ones((4, 4, 4), dtype=np.float32), "max_voxels": 8})
        )
        self.assertEqual(downsampled.value.shape, (2, 2, 2))
        self.assertTrue(downsampled.value.flags.f_contiguous)

        small = np.random.default_rng(3).normal(size=(9, 8, 5)).astype(np.float32)
        rotated = cpu.rotate_volume(small, 11.0)
        expected_rotated = scipy_rotate(
            small, 11.0, axes=(0, 1), reshape=False, order=1, mode="constant", cval=0.0, prefilter=True
        )
        np.testing.assert_array_equal(rotated, expected_rotated)
        self.assertTrue(rotated.flags.f_contiguous)

    def test_pipeline_job_objects_remain_duck_compatible(self):
        from bandscope.rendering.refresh_pipeline import ComputeJob as PipelineJob

        result = CpuComputeBackend(max_workers=1).execute(
            PipelineJob(
                "axis_prefix",
                {"data": np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32), "axis": 0},
            )
        )
        self.assertEqual(result.backend, "CPU")
        np.testing.assert_array_equal(
            result.value, np.array([[1.0, 2.0], [4.0, 6.0]], dtype=np.float32)
        )
        result.metadata["tag"] = "ok"
        self.assertEqual(result.metadata["tag"], "ok")

    def test_backend_manager_uses_contract_budget_and_falls_back_to_cpu(self):
        class UnavailableGpu:
            available = False
            error = RuntimeError("no cuda")

            def free_unused_memory(self):
                pass

        manager = BackendManager(mode="NVIDIA GPU", gpu_backend=UnavailableGpu())
        self.assertEqual(manager.mode, "CPU")
        self.assertIs(manager.resource_budget, DEFAULT_RESOURCE_BUDGET)
        custom = ResourceBudget(max_bytes=1024)
        manager = BackendManager(mode="Auto", gpu_backend=UnavailableGpu(), budget=custom)
        self.assertIs(manager.resource_budget, custom)

        class FailingGpu:
            available = True

            def execute(self, _job):
                raise MemoryError("simulated cuda oom")

            def free_unused_memory(self):
                pass

        manager = BackendManager(mode="Auto", gpu_backend=FailingGpu())
        result = manager.execute(
            ComputeJob("preview_downsample", {"data": np.ones((4, 4, 4), dtype=np.float32)})
        )
        self.assertEqual(result.backend, "CPU")
        self.assertIn("simulated cuda oom", result.metadata["gpu_fallback_error"])
        # The manager stays in Auto mode; the selected backend name still reflects
        # the probed GPU availability (per-call fallback is reported in metadata).
        self.assertEqual(manager.mode, "Auto")
        self.assertEqual(manager.selected_backend_name(), "NVIDIA GPU")

    def test_cache_budget_helpers_unchanged(self):
        cache = ArrayLRUCache(max_bytes=64)
        cache.put("a", np.zeros(8, dtype=np.float32))
        cache.put("b", np.zeros(8, dtype=np.float32))
        self.assertEqual(cache.get("a").dtype, np.float32)
        cache.set_budget(16)
        self.assertLessEqual(cache.current_bytes, 16)
        self.assertGreater(recommended_host_cache_budget(), 0)


if __name__ == "__main__":
    unittest.main()
