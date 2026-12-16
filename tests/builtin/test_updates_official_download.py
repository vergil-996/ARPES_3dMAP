# -*- coding: utf-8 -*-
"""builtin.updates 官方目录插件包下载（CCR-3）测试：成功、摘要/大小不符、验签失败、
非 HTTPS 拒绝、失败不留半成品、默认目录与目录条目资源暴露。全部离线（假 opener）。"""
from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path

from bandscope.builtin.updates import catalog, net, trust
from bandscope.builtin.updates.catalog import FetchedCatalog, parse_catalog, store_cached_catalog
from bandscope.builtin.updates.service import (
    CODE_ENTRY_NOT_FOUND,
    CODE_INTEGRITY_FAILED,
    CODE_UNTRUSTED_URL,
    UpdateService,
)
from tests.builtin.test_updates_support import (
    GITHUB_ASSET_BASE,
    TEST_KEY_ID,
    FakeCatalogClient,
    FakeOpener,
    make_asset,
    make_catalog_payload,
    make_entry,
    make_keys,
    sha256_hex,
    signed_catalog_bytes,
)
from tests.support.plugin2_harness import HarnessSettingsStore

PACKAGE_NAME = "demo.plugin-1.0.0.bsplugin"


def _signature_bytes(private_key, package_bytes: bytes, *, key_id: str = TEST_KEY_ID) -> bytes:
    envelope = trust.build_signature(
        private_key,
        package_bytes,
        purpose=trust.PURPOSE_PLUGIN,
        key_id=key_id,
    )
    return (json.dumps(envelope.to_payload(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class _Ctx:
    def __init__(self, store, data_dir=None):
        self._store = store
        self.logger = logging.getLogger("test.updates.download")
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.events = []

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        self.events.append((topic, dict(payload)))


class OfficialPackageDownloadTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()
        self.store = HarnessSettingsStore()
        self.ctx = _Ctx(self.store)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache_dir = self.root / "plugins"
        self.package_bytes = b"PK-FAKE-BSPLUGIN-PACKAGE-CONTENT"

    def _signed_entry(self, *, signer=None, package_bytes=None):
        package_bytes = package_bytes if package_bytes is not None else self.package_bytes
        signer = signer or self.key
        sig_bytes = _signature_bytes(signer, package_bytes)
        package = make_asset(PACKAGE_NAME, package_bytes)
        signature = make_asset(PACKAGE_NAME + ".sig", sig_bytes)
        entry = {
            "id": "demo.plugin",
            "plugin_id": "demo.plugin",
            "name": "演示插件",
            "version": "1.0.0",
            "requires_app": ">=2.0.0,<3.0.0",
            "api_version": "2.0",
            "package": package,
            "signature": signature,
            "signed": True,
        }
        return entry, {package["url"]: package_bytes, signature["url"]: sig_bytes}

    def _service(self, opener=None, *, ctx=None, cache_dir=None, trusted_keys=None):
        return UpdateService(
            ctx if ctx is not None else self.ctx,
            cache_dir=cache_dir if cache_dir is not None else self.cache_dir,
            trusted_keys=self.keys if trusted_keys is None else trusted_keys,
            opener=opener if opener is not None else FakeOpener({}),
        )

    def test_download_success_verifies_digest_and_signature(self):
        entry, mapping = self._signed_entry()
        opener = FakeOpener(mapping)
        service = self._service(opener)
        target_dir = self.root / "out"
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ok")
        package_path = Path(result["path"])
        signature_path = Path(result["signature_path"])
        self.assertEqual(package_path, target_dir / PACKAGE_NAME)
        self.assertEqual(package_path.read_bytes(), self.package_bytes)
        self.assertEqual(signature_path, trust.sidecar_path(package_path))
        self.assertTrue(signature_path.is_file())
        self.assertEqual(
            sorted(opener.calls),
            sorted([entry["package"]["url"], entry["signature"]["url"]]),
        )
        self.assertEqual(list(target_dir.glob("*.part")), [])

    def test_digest_mismatch_reports_integrity_failure_without_leftovers(self):
        entry, mapping = self._signed_entry()
        tampered = dict(mapping)
        tampered[entry["package"]["url"]] = b"TAMPERED-BSPLUGIN-PACKAGE-CONTENT"
        target_dir = self.root / "out"
        target_dir.mkdir()
        service = self._service(FakeOpener(tampered))
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], CODE_INTEGRITY_FAILED)
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_size_mismatch_reports_integrity_failure_without_leftovers(self):
        entry, mapping = self._signed_entry()
        entry["package"] = dict(entry["package"])
        entry["package"]["size"] = len(self.package_bytes) - 1
        target_dir = self.root / "out"
        service = self._service(FakeOpener(mapping))
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], CODE_INTEGRITY_FAILED)
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_invalid_signature_is_rejected_and_files_removed(self):
        attacker_key, _ = make_keys()
        entry, mapping = self._signed_entry(signer=attacker_key)
        target_dir = self.root / "out"
        target_dir.mkdir()
        service = self._service(FakeOpener(mapping))
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "signature_invalid")
        self.assertIn("验签失败", result["message"])
        self.assertEqual(result["path"], "")
        self.assertEqual(result["signature_path"], "")
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_signature_download_digest_mismatch_leaves_no_package(self):
        entry, mapping = self._signed_entry()
        tampered = dict(mapping)
        tampered[entry["signature"]["url"]] = b"not-the-signature"
        target_dir = self.root / "out"
        target_dir.mkdir()
        service = self._service(FakeOpener(tampered))
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], CODE_INTEGRITY_FAILED)
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_non_https_and_untrusted_host_are_refused_without_network(self):
        for url in (
            "http://github.com/example/bandscope/releases/download/v1/demo.bsplugin",
            "https://evil.example.com/demo.bsplugin",
        ):
            with self.subTest(url=url):
                entry, mapping = self._signed_entry()
                entry["package"] = dict(entry["package"])
                entry["package"]["url"] = url
                opener = FakeOpener(mapping)
                service = self._service(opener)
                target_dir = self.root / "out"
                result = service.download_official_package(entry, target_dir=str(target_dir))
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], CODE_UNTRUSTED_URL)
                self.assertEqual(opener.calls, [])
                self.assertFalse(target_dir.exists() and any(target_dir.iterdir()))

    def test_network_failure_leaves_no_partial_files(self):
        entry, mapping = self._signed_entry()
        broken = dict(mapping)
        broken[entry["package"]["url"]] = net.NetworkError("无法连接下载服务：模拟断网")
        target_dir = self.root / "out"
        target_dir.mkdir()
        service = self._service(FakeOpener(broken))
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "download_failed")
        self.assertIn("模拟断网", result["message"])
        self.assertEqual(list(target_dir.iterdir()), [])

    def test_unsigned_entry_downloads_without_signature(self):
        package = make_asset(PACKAGE_NAME, self.package_bytes)
        entry = {
            "plugin_id": "demo.plugin",
            "version": "1.0.0",
            "package": package,
            "signed": False,
        }
        opener = FakeOpener({package["url"]: self.package_bytes})
        service = self._service(opener)
        target_dir = self.root / "out"
        result = service.download_official_package(entry, target_dir=str(target_dir))
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["signature_path"], "")
        self.assertTrue(Path(result["path"]).is_file())

    def test_default_target_dir_uses_plugin_data_directory(self):
        data_dir = self.root / "plugin-data"
        ctx = _Ctx(self.store, data_dir=data_dir)
        entry, mapping = self._signed_entry()
        service = self._service(FakeOpener(mapping), ctx=ctx)
        result = service.download_official_package(entry)
        self.assertTrue(result["ok"], result)
        package_path = Path(result["path"])
        self.assertTrue(package_path.is_file())
        self.assertIn(data_dir, package_path.parents)
        self.assertEqual(package_path.parent.parent, data_dir / "downloads")
        self.assertTrue(Path(result["signature_path"]).is_file())

    def test_entry_without_assets_resolves_from_verified_catalog_cache(self):
        entry, mapping = self._signed_entry()
        payload = make_catalog_payload([entry])
        catalog_obj = parse_catalog(payload)
        signature = signed_catalog_bytes(self.key, payload)
        self.assertTrue(
            store_cached_catalog(
                catalog_obj,
                payload,
                signature,
                directory=self.cache_dir,
                trusted_keys=self.keys,
            )
        )
        opener = FakeOpener(mapping)
        service = self._service(opener)
        target_dir = self.root / "out"
        result = service.download_official_package(
            {"plugin_id": "demo.plugin", "version": "1.0.0"}, target_dir=str(target_dir)
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(Path(result["path"]).read_bytes(), self.package_bytes)
        self.assertTrue(Path(result["signature_path"]).is_file())

        missing = service.download_official_package(
            {"plugin_id": "missing.plugin", "version": "9.9.9"}, target_dir=str(target_dir)
        )
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], CODE_ENTRY_NOT_FOUND)

    def test_fetch_official_catalog_exposes_package_assets(self):
        entry = make_entry(
            "demo.plugin",
            "1.0.0",
            signed=True,
            private_key=self.key,
        )
        payload = make_catalog_payload([entry])
        fetched = FetchedCatalog(
            catalog=parse_catalog(payload),
            payload=payload,
            signature=signed_catalog_bytes(self.key, payload),
            verified_at="2026-12-16T10:00:00+00:00",
        )
        service = UpdateService(
            self.ctx,
            cache_dir=self.cache_dir,
            trusted_keys=self.keys,
            opener=FakeOpener({}),
            catalog_client_factory=lambda *_args: FakeCatalogClient(fetched),
        )
        result = service.fetch_official_catalog(installed_versions={})
        self.assertTrue(result["ok"])
        row = next(item for item in result["entries"] if item["plugin_id"] == "demo.plugin")
        self.assertEqual(row["package"]["name"], entry["package"]["name"])
        self.assertEqual(row["package"]["url"], entry["package"]["url"])
        self.assertEqual(row["package"]["sha256"], entry["package"]["sha256"])
        self.assertEqual(row["signature"]["url"], entry["signature"]["url"])
        self.assertEqual(row["signature"]["sha256"], entry["signature"]["sha256"])


if __name__ == "__main__":
    unittest.main()
