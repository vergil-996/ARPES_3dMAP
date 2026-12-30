"""Managed disk paths must keep working data separate from disposable files."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
from scipy.io import savemat

from bandscope.builtin.agent.one_shot import FakeRunner, run_oneshot
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.sessions import Session
from bandscope.builtin.agent.skills import SkillError, SkillStore
from bandscope.builtin.data.service import DataService
from bandscope.builtin.export.blender import _recipe_workspace
from bandscope.builtin.export.blender_index import BlenderProjectIndexStore, blender_log_path, default_blender_index_path
from bandscope.kernel.storage_paths import StoragePaths


class StorageConsumersTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.storage = StoragePaths(self.root / "科学数据", self.root / "工作缓存")
        self.addCleanup(self.storage.close)
        self.tmp = Path(self.storage.path("tmp"))
        self.ctx = SimpleNamespace(
            data_dir=self.storage.data / "plugin-data" / "builtin.agent",
            get_service=lambda key, required=False: self.storage if key == "kernel.storage_paths" else None,
        )

    def test_mat_conversion_follows_source_lifetime_including_discard_failure_and_shutdown(self):
        source = self.root / "实验.mat"
        data = np.arange(60, dtype="f").reshape(4, 3, 5)
        savemat(source, {"sample": data})
        original = source.read_bytes()
        service = DataService(storage=self.storage)
        self.addCleanup(service.close)
        pending, error = service.prepare_source(source)
        self.assertIsNone(error)
        folder = pending.temp_paths[0]
        self.assertEqual(folder.parent, self.tmp)
        self.assertTrue((folder / "实验.npz").is_file())
        loaded = service.load_source(source)
        self.assertTrue(loaded.ok, loaded.message)
        self.assertEqual(service.source_provenance(loaded.source_id)["file_path"], str(source))
        service.discard_prepared_source(pending)
        self.assertFalse(folder.exists())
        self.assertEqual(len(list(self.tmp.glob("*/实验.npz"))), 1)
        np.testing.assert_array_equal(service.capture_view_data(scope="source_raw").array, data)
        service.unload_source(loaded.source_id)
        self.assertEqual(list(self.tmp.iterdir()), [])
        with patch("bandscope.core.data_trans.convert", side_effect=OSError("full")):
            self.assertFalse(service.load_source(source).ok)
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertTrue(service.load_source(source).ok)
        service.close()
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertEqual(source.read_bytes(), original)

    def test_agent_uses_plugin_sessions_managed_skills_and_explicit_skill_override(self):
        with patch.dict(os.environ, BANDSCOPE_AGENT_HOME=""):
            runtime = AgentRuntime(self.ctx)
            self.addCleanup(runtime.close)
            self.assertEqual(runtime.sessions_store.root, self.ctx.data_dir / "sessions")
            self.assertEqual(runtime.skill_store.root, self.storage.data / "agent" / "skills")
            runtime.skill_store.save("积分", "摘要", "步骤")
            self.assertEqual(len(list(runtime.skill_store.root.glob("*/SKILL.md"))), 1)
        with patch.dict(os.environ, BANDSCOPE_AGENT_HOME=str(self.root / "独立")):
            self.assertEqual(SkillStore(storage=self.storage).root, self.root / "独立" / "skills")
        self.assertFalse(self.tmp.exists())

    def test_offline_managed_data_does_not_redirect_or_recreate_files(self):
        with patch.dict(os.environ, BANDSCOPE_AGENT_HOME="", BANDSCOPE_BLENDER_INDEX_PATH=""), \
                patch.object(self.storage, "check_data") as check:
            agent = AgentRuntime(self.ctx)
            self.addCleanup(agent.close)
            index = BlenderProjectIndexStore(ctx=self.ctx)
            check.side_effect = ValueError("root identity changed")
            unsaved = Session()
            with self.assertRaises(OSError):
                agent.sessions_store.save(unsaved)
            self.assertFalse(unsaved.saved)
            with self.assertRaises(SkillError):
                agent.skill_store.save("积分", "摘要", "步骤")
            self.assertIsNone(agent.project_groups.create_group("group"))
            result = agent.projects.delete_file("test.plugin", "entry.py")
            self.assertEqual(result["error_code"], "input_unavailable")
            with self.assertRaises(OSError):
                index.create_group("test")
            self.assertFalse(index.path.exists())
            outside = self.root / "external"
            outside.mkdir()
            agent.sessions_store.save_in_recovery_folder(unsaved, outside)
            self.assertTrue(unsaved.saved)
            self.assertTrue(list(outside.rglob("*.json")))

    def test_oneshot_releases_after_export_and_on_runner_construction_failure(self):
        args = {
            "request_id": "temp-1", "inputs": [{"name": "signal", "kind": "curve"}],
            "code": "def compute(inputs, params):\n    return {'y': inputs['signal']['data']}\n",
            "outputs": [{"name": "y", "kind": "curve", "unit": "", "axes": ["E"], "filename": "y.npz"}],
        }
        export = self.root / "用户输出"
        options = dict(
            resolve_inputs=lambda spec: {
                "data": np.arange(3.), "axes": [{"role": "X", "label": "E", "unit": "eV",
                                                "values": np.arange(3.), "indices": np.arange(3)}],
            },
            export_dir=export, storage=self.storage,
        )
        observed = []

        def factory(base, timeout):
            observed.append((base.parent, list(base.iterdir())))
            if len(observed) == 1:
                raise OSError("runner unavailable")
            return FakeRunner()

        with patch("bandscope.builtin.agent.one_shot.isolation_status", return_value={"ok": True}):
            self.assertFalse(run_oneshot(args, runner_factory=factory, **options)["ok"])
            self.assertEqual(list(self.tmp.iterdir()), [])
            result = run_oneshot(args, runner_factory=factory, **options)
        self.assertTrue(result["ok"], result)
        self.assertEqual(observed, [(self.tmp, []), (self.tmp, [])])
        self.assertEqual(list(self.tmp.iterdir()), [])
        with np.load(export / "y.npz") as saved:
            np.testing.assert_array_equal(saved["output"], np.arange(3.))

    def test_blender_index_logs_and_internal_recipe_are_separate(self):
        with patch.dict(os.environ, BANDSCOPE_BLENDER_INDEX_PATH=""):
            self.assertEqual(default_blender_index_path(self.ctx), Path(self.storage.path("blender_index")))
        for operation in ("export", "update"):
            self.assertEqual(blender_log_path(self.ctx, operation).parent, self.storage.cache / "logs")
        with self.assertRaisesRegex(OSError, "cancel"):
            with _recipe_workspace(self.ctx) as temp:
                self.assertEqual(temp.parent, self.tmp)
                (temp / "merged.bsview.json").write_text("{}", encoding="utf-8")
                raise OSError("cancel")
        self.assertEqual(list(self.tmp.iterdir()), [])
