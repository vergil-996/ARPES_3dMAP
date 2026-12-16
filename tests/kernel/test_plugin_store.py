# -*- coding: utf-8 -*-
"""内核插件存储层单测（合成目录与临时根，不依赖真实用户数据）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from bandscope.contracts.errors import ErrorCode
from bandscope.kernel import packaging
from bandscope.kernel import plugin_store as store_module


def _write_staging(base: Path, files: dict) -> Path:
    directory = base / "staging"
    directory.mkdir(parents=True, exist_ok=True)
    for relative, data in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return directory


class PluginStoreTests(unittest.TestCase):
    def test_lazy_root_add_list_toggle_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "plugins"
            store = store_module.PluginStore(root)
            # 只读访问不创建安装根（空用户目录首启惰性）。
            state = store.read_state()
            self.assertEqual(state.revision, 0)
            self.assertEqual(dict(state.entries), {})
            self.assertEqual(state.error, "")
            self.assertEqual(store.list_installed(), ())
            self.assertFalse(root.exists())

            files = {
                "plugin.json": b'{"id":"demo.plugin","version":"1.0.0"}\n',
                "entry.py": b"VALUE = 1\n",
            }
            staging = _write_staging(base, files)
            digest = packaging.content_digest(files)
            entry = store.add(
                "demo.plugin",
                "1.0.0",
                staging,
                enabled=True,
                origin="local_unsigned",
                package_sha256="a" * 64,
                source={"kind": "local", "accepted_unverified": True},
                expected_digest=digest,
            )
            self.assertEqual(entry.plugin_id, "demo.plugin")
            self.assertEqual(entry.version, "1.0.0")
            self.assertEqual(entry.digest, digest)
            self.assertTrue(entry.enabled)
            self.assertEqual(entry.path, f"installed/demo.plugin/1.0.0/{digest}")
            self.assertTrue(store.registry_path.is_file())
            self.assertFalse(staging.exists(), "成功后暂存目录应已移动")
            content_dir = store.entry_path(entry)
            self.assertTrue(content_dir.is_dir())
            self.assertEqual(store_module.compute_content_digest(content_dir), digest)

            state = store.read_state()
            self.assertEqual(state.error, "")
            self.assertEqual(state.revision, 1)
            self.assertEqual(list(state.entries), ["demo.plugin"])
            listed = store.list_installed()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0].digest, digest)

            disabled = store.set_enabled("demo.plugin", False)
            self.assertFalse(disabled.enabled)
            state = store.read_state()
            self.assertFalse(state.entries["demo.plugin"].enabled)
            self.assertEqual(state.revision, 2)

            removed = store.remove("demo.plugin")
            self.assertEqual(removed.plugin_id, "demo.plugin")
            self.assertFalse((root / "installed" / "demo.plugin").exists())
            state = store.read_state()
            self.assertEqual(dict(state.entries), {})
            self.assertEqual(state.revision, 3)
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.remove("demo.plugin")
            self.assertEqual(ctx.exception.code, ErrorCode.PLUGIN_NOT_LOADED)

            # 原子写不留下临时文件。
            leftovers = [p.name for p in root.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])
            payload = json.loads(store.registry_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], store_module.REGISTRY_VERSION)
            self.assertEqual(payload["revision"], 3)

    def test_duplicate_id_and_bad_ids_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            store = store_module.PluginStore(base / "plugins")
            staging = _write_staging(base, {"plugin.json": b"{}\n"})
            store.add("demo.plugin", "1.0.0", staging, origin="local_unsigned")
            second = _write_staging(base, {"plugin.json": b"{}\n", "other.py": b"x=1\n"})
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.add("demo.plugin", "2.0.0", second, origin="local_unsigned")
            self.assertEqual(ctx.exception.code, ErrorCode.FILE_EXISTS)
            self.assertEqual(store.read_state().revision, 1)
            self.assertTrue(second.is_dir(), "重复 ID 被拒不消耗调用方的暂存目录")

            reserved = _write_staging(base / "reserved", {"plugin.json": b"{}\n"})
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.add("builtin.evil", "1.0.0", reserved, origin="local_unsigned")
            self.assertEqual(ctx.exception.code, ErrorCode.RESERVED_PLUGIN_ID)

            invalid = _write_staging(base / "invalid", {"plugin.json": b"{}\n"})
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.add("Bad ID", "1.0.0", invalid, origin="local_unsigned")
            self.assertEqual(ctx.exception.code, ErrorCode.MANIFEST_INVALID)

    def test_digest_matches_packaging_and_ignores_bytecode_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            files = {
                "plugin.json": b'{"id":"digest.demo"}\n',
                "entry.py": b"VALUE = 2\n",
                "assets/data.txt": b"hello\n",
            }
            staging = _write_staging(base, files)
            (staging / "__pycache__").mkdir()
            (staging / "__pycache__" / "entry.cpython-311.pyc").write_bytes(b"cache")
            (staging / ".hidden").write_text("ignore", encoding="utf-8")
            self.assertEqual(
                store_module.compute_content_digest(staging),
                packaging.content_digest(files),
            )

    def test_corrupt_registry_is_preserved_and_mutation_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "plugins"
            root.mkdir(parents=True)
            registry = root / "registry.json"
            registry.write_text("{broken", encoding="utf-8")
            store = store_module.PluginStore(root)
            state = store.read_state()
            self.assertNotEqual(state.error, "")
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.list_installed()
            self.assertEqual(ctx.exception.code, ErrorCode.INVALID_PARAMS)
            staging = _write_staging(base, {"plugin.json": b"{}\n"})
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.add("demo.plugin", "1.0.0", staging, origin="local_unsigned")
            self.assertEqual(ctx.exception.code, ErrorCode.INVALID_PARAMS)
            self.assertEqual(registry.read_text(encoding="utf-8"), "{broken", "损坏登记表必须原样保留")

    def test_root_lock_is_reentrant_and_creates_root_lazily(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugins"
            store = store_module.PluginStore(root)
            self.assertFalse(root.exists())
            with store.lock():
                self.assertTrue(root.is_dir())
                self.assertTrue(store.lock_path.is_file())
                with store.lock():
                    self.assertTrue(root.is_dir())

    def test_same_version_with_different_content_is_refused_for_orphan_version_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "plugins"
            store = store_module.PluginStore(root)
            first = _write_staging(base / "one", {"plugin.json": b"{}\n", "a.py": b"a=1\n"})
            store.add("demo.plugin", "1.0.0", first, origin="local_unsigned")
            store.remove("demo.plugin")
            # 人为留下同版本不同摘要的孤儿目录（模拟上次发布错误）。
            orphan = store.installed_dir / "demo.plugin" / "1.0.0" / ("b" * 64)
            orphan.mkdir(parents=True)
            second = _write_staging(base / "two", {"plugin.json": b"{}\n", "b.py": b"b=2\n"})
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.add("demo.plugin", "1.0.0", second, origin="local_unsigned")
            self.assertEqual(ctx.exception.code, ErrorCode.FILE_EXISTS)

    def test_replace_keeps_previous_good_and_promote_clears_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "plugins"
            store = store_module.PluginStore(root)
            files1 = {
                "plugin.json": b'{"id":"demo.upgrade","version":"1.0.0"}\n',
                "entry.py": b"VALUE = 1\n",
            }
            staging1 = _write_staging(base / "v1", files1)
            digest1 = packaging.content_digest(files1)
            first = store.add("demo.upgrade", "1.0.0", staging1, origin="local_unsigned")
            self.assertEqual(first.digest, digest1)
            self.assertEqual(first.previous_version, "")

            files2 = {
                "plugin.json": b'{"id":"demo.upgrade","version":"2.0.0"}\n',
                "entry.py": b"VALUE = 2\n",
            }
            staging2 = _write_staging(base / "v2", files2)
            digest2 = packaging.content_digest(files2)
            second = store.replace(
                "demo.upgrade",
                "2.0.0",
                staging2,
                origin="local_unsigned",
                expected_digest=digest2,
            )
            self.assertEqual(second.version, "2.0.0")
            self.assertEqual(second.digest, digest2)
            self.assertEqual(second.previous_version, "1.0.0")
            self.assertEqual(second.previous_good["digest"], digest1)
            self.assertTrue(second.enabled, "升级默认保留原启用状态")
            state = store.read_state()
            self.assertEqual(state.entries["demo.upgrade"].previous_version, "1.0.0")
            self.assertTrue(store.content_dir("demo.upgrade", "1.0.0", digest1).is_dir())
            self.assertTrue(store.content_dir("demo.upgrade", "2.0.0", digest2).is_dir())

            # 同版本不同内容拒绝覆盖，原登记与备份保持不变。
            files_bad = {
                "plugin.json": b'{"id":"demo.upgrade","version":"2.0.0"}\n',
                "entry.py": b"VALUE = 999\n",
            }
            staging_bad = _write_staging(base / "vbad", files_bad)
            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.replace("demo.upgrade", "2.0.0", staging_bad, origin="local_unsigned")
            self.assertEqual(ctx.exception.code, ErrorCode.FILE_EXISTS)
            self.assertEqual(store.read_state().entries["demo.upgrade"].digest, digest2)

            promoted = store.promote_previous("demo.upgrade")
            self.assertEqual(promoted.version, "1.0.0")
            self.assertEqual(promoted.digest, digest1)
            self.assertEqual(promoted.previous_version, "")
            self.assertTrue(promoted.enabled)
            self.assertEqual(store.read_state().entries["demo.upgrade"].previous_good, None)

            removed = store.prune_unreferenced("demo.upgrade")
            self.assertIn(f"installed/demo.upgrade/2.0.0/{digest2}", removed)
            self.assertFalse(store.content_dir("demo.upgrade", "2.0.0", digest2).exists())
            self.assertTrue(store.content_dir("demo.upgrade", "1.0.0", digest1).is_dir())

            with self.assertRaises(store_module.PluginStoreError) as ctx:
                store.promote_previous("demo.upgrade")
            self.assertEqual(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
