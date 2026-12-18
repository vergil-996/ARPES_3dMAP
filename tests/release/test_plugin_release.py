"""Exercise the actual shipping archives with disposable signing keys."""
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from bandscope.app_metadata import APP_VERSION
from bandscope.builtin.updates import catalog, trust as client_trust
from bandscope.kernel import trust
from scripts.release import build_plugin, build_plugin_catalog as builder, check_release_version, publish_matelab
from tests.plugins._official_support import PLUGIN_IDS
from tests.support.plugins import sign_archive, test_signing_key


class PluginReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / catalog.CATALOG_FILENAME
        self.key_id, self.key, keys = test_signing_key()
        for module in (client_trust, trust):
            patcher = patch.dict(module.TRUSTED_PLUGIN_KEYS, keys, clear=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.packages = []

    def sign(self, path, purpose=trust.PURPOSE_CATALOG):
        return sign_archive(path, key_id=self.key_id, private_key=self.key, purpose=purpose)

    def package(self, plugin_id):
        path = build_plugin.build(plugin_id, self.root)
        build_plugin.verify_archive(path)
        self.sign(path, trust.PURPOSE_PLUGIN)
        self.packages.append(path)
        return path

    def build(self, **kwargs):
        builder.build(self.packages, tag=f"v{APP_VERSION}", output=self.output, **kwargs)
        self.sign(self.output)
        return catalog.load_catalog(self.output)

    def previous(self, **changes):
        payload = json.loads(self.output.read_bytes())
        payload["plugins"][0].update(changes)
        payload["revision"] = 42
        path = self.root / "previous.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.sign(path)
        return path

    def test_official_archives_and_matelab_payload(self):
        for plugin_id in PLUGIN_IDS:
            self.package(plugin_id)
        index = self.build()
        self.assertEqual({e.plugin_id for e in index.entries}, set(PLUGIN_IDS))
        self.assertEqual(index.revision, 1)
        source = SimpleNamespace(open_asset=lambda name, **kwargs: (self.root / name).open("rb"))
        client = catalog.CatalogClient(source)
        for entry in index.entries:
            downloaded = client.download_package(entry, self.root / "client")
            self.assertTrue(downloaded.verified)
            build_plugin.verify_archive(downloaded.path)
        paths = publish_matelab._plugin_files(self.output, self.root, APP_VERSION)
        self.assertCountEqual(paths, [self.output, *self.packages,
                                      *(trust.sidecar_path(p) for p in [self.output, *self.packages])])
        self.assertEqual(self.build(merge=self.previous()).revision, 43)

    def test_cli_main_generates_catalog_and_reports_effective_revision(self):
        # 发布工作流走的是 main()（命令行），不是 build()；成功提示里的修订号必须取自
        # 已写出的目录，不能引用未定义的名字（曾导致 CI「Build the extension catalog」
        # 在目录已正确写出后仍以 NameError 退出 1）。
        for plugin_id in PLUGIN_IDS:
            self.package(plugin_id)
        packages = [str(path) for path in self.packages]
        self.assertEqual(
            builder.main(["--tag", f"v{APP_VERSION}", "--output", str(self.output), *packages]),
            0,
        )
        self.assertTrue(self.output.is_file())
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8"))["revision"], 1)

        previous = self.previous()
        self.assertEqual(
            builder.main([
                "--tag", f"v{APP_VERSION}", "--output", str(self.output),
                "--merge", str(previous), *packages,
            ]),
            0,
        )
        self.assertEqual(json.loads(self.output.read_text(encoding="utf-8"))["revision"], 43)

    def test_metadata_rejects_kernel_version_drift(self):
        tag = f"v{APP_VERSION}"
        self.assertEqual(check_release_version.main(tag), 0)
        with patch.object(check_release_version, "KERNEL_APP_VERSION", "0.0.0"):
            self.assertNotEqual(check_release_version.main(tag), 0)

    def test_legacy_entries_are_not_republished(self):
        self.package(PLUGIN_IDS[0])
        self.build()
        old = self.previous(version="1.0.0", api_version=5, requires_app="<2.0.0")
        payload = json.loads(old.read_bytes())
        payload["host"] = {"app_version": "1.28.0", "api_versions": [5]}
        old.write_text(json.dumps(payload), encoding="utf-8")
        self.sign(old)
        index = self.build(merge=old)
        self.assertEqual([e.api_version for e in index.entries], ["2.0"])
        self.assertEqual(index.revision, 43)

    def test_invalid_history_fails_closed(self):
        self.package(PLUGIN_IDS[0])
        self.build()
        old = self.previous()
        with self.assertRaises(builder.CatalogBuildError):
            self.build(merge=old, revision=42)
        old.write_bytes(old.read_bytes() + b" ")
        with self.assertRaises(catalog.CatalogError):
            self.build(merge=old)
        trust.sidecar_path(old).unlink()
        with self.assertRaises(catalog.CatalogError):
            self.build(merge=old)

    def test_version_rollback_and_changed_content(self):
        self.package(PLUGIN_IDS[0])
        self.build()
        with self.assertRaises(builder.CatalogBuildError):
            self.build(merge=self.previous(version="99.0.0"))
        package = json.loads(self.output.read_bytes())["plugins"][0]["package"]
        package["sha256"] = "a" * 64
        with self.assertRaises(builder.CatalogBuildError):
            self.build(merge=self.previous(package=package))

    def test_matelab_rejects_valid_signature_with_wrong_catalog_digest(self):
        path = self.package(PLUGIN_IDS[0])
        self.build()
        path.write_bytes(b"x" * path.stat().st_size)
        self.sign(path, trust.PURPOSE_PLUGIN)
        with self.assertRaisesRegex(SystemExit, "SHA-256"):
            publish_matelab._plugin_files(self.output, self.root, APP_VERSION)
