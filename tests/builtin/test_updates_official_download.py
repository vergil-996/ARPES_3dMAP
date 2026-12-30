# -*- coding: utf-8 -*-
"""builtin.updates 官方目录插件包下载（CCR-3）测试：成功、摘要/大小不符、验签失败、
非 HTTPS 拒绝、失败不留半成品、默认目录与目录条目资源暴露。全部离线（假 opener）。"""
from __future__ import annotations

import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bandscope.builtin.shell.plugin_manager import DefaultPluginAdminBackend
from bandscope.builtin.updates import catalog, net, trust
from bandscope.builtin.updates.catalog import FetchedCatalog, parse_catalog, store_cached_catalog
from bandscope.builtin.updates.service import (
    CODE_ENTRY_NOT_FOUND,
    CODE_INTEGRITY_FAILED,
    CODE_UNTRUSTED_URL,
    UpdateService,
)
from bandscope.builtin.updates.sources import SOURCE_MATELAB
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.storage_paths import StoragePaths
from tests.builtin.test_updates_support import (
    GITHUB_ASSET_BASE,
    TEST_KEY_ID,
    FakeCatalogClient,
    FakeOpener,
    FakeResponse,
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

    def test_shell_success_discards_only_its_own_download_after_kernel_install(self):
        entry, mapping = self._signed_entry()
        storage = StoragePaths(self.root / "data", self.root / "cache")
        services = {"kernel.storage_paths": storage}
        self.ctx.get_service = lambda key, required=False: services.get(key)
        service = self._service(FakeOpener(mapping))
        services["core.updates"] = service
        seen = []

        def install(path):
            file = Path(path)
            self.assertEqual(file.parent.parent, storage.cache / "downloads")
            self.assertTrue(file.exists())
            self.assertTrue(trust.sidecar_path(file).exists())
            seen.append(file)
            return {"ok": len(seen) > 1, "message": "install"}

        def publish(topic, payload):
            self.assertEqual(topic, "shell.official_package_installed")
            service._package_installed(payload)

        self.ctx.publish = publish
        services["kernel.plugin_admin"] = SimpleNamespace(install_package=install)
        backend = DefaultPluginAdminBackend(SimpleNamespace(_ctx=self.ctx))
        self.assertFalse(backend.install_catalog_entry(entry).ok)
        self.assertTrue(backend.install_catalog_entry(entry).ok)
        self.assertTrue(seen[0].is_file())
        self.assertTrue(trust.sidecar_path(seen[0]).is_file())
        self.assertFalse(seen[1].parent.exists())

    def test_public_catalog_api_cannot_request_an_external_path(self):
        service = self._service()
        target = self.root / "custom"
        with caller_scope("other.plugin"), patch.object(service, "create_catalog_client") as factory:
            result = service.fetch_official_catalog(destination_dir=target)
            self.assertEqual(result["code"], "not_authorized")
            factory.assert_not_called()
            self.assertFalse(target.exists())
            self.assertEqual(service.fetch_official_catalog(refresh=False)["code"], "catalog_unavailable")

    def test_locked_plugin_retries_only_after_install_and_preserves_explicit_output(self):
        entry, mapping = self._signed_entry()
        service = self._service(FakeOpener(mapping))
        self.addCleanup(service.shutdown)
        managed = service.download_official_package(entry)
        pending = service.download_official_package(entry)
        explicit = service.download_official_package(entry, target_dir=str(self.root / "custom"))
        path = Path(managed["path"])
        with patch.object(Path, "unlink", side_effect=PermissionError("busy")), \
                patch("threading.Timer") as timer:
            service._package_installed({"download_id": managed["download_id"]})
            timer.return_value.start.assert_called_once()
            self.assertTrue(path.is_file())
            timer.call_args.args[1](*timer.call_args.args[2])
            self.assertTrue(path.is_file())
        service._retry_packages()
        self.assertFalse(path.parent.exists())
        self.assertTrue(Path(pending["path"]).is_file())
        self.assertTrue(Path(explicit["path"]).is_file())
        self.assertNotIn("pending_package_cleanup", self.store.all())

    def test_resume_partial_plugin_cleanup_after_restart_and_cache_change(self):
        entry, mapping = self._signed_entry()
        old = StoragePaths(self.root / "data", self.root / "cache")
        self.ctx.get_service = lambda key, required=False: old
        service = self._service(FakeOpener(mapping))
        managed = service.download_official_package(entry)
        path = Path(managed["path"])
        signature = Path(managed["signature_path"])
        original = Path.unlink

        def unlink(item):
            if item == signature:
                raise PermissionError("locked")
            original(item)

        with patch.object(Path, "unlink", unlink):
            service._package_installed({"download_id": managed["download_id"]})
        service.shutdown()
        self.assertFalse(path.exists())
        self.assertTrue(signature.exists())
        current = StoragePaths(old.data, self.root / "new-cache")
        current.previous_caches = lambda: (str(old.cache),)
        self.ctx.get_service = lambda key, required=False: current
        restarted = self._service()
        self.addCleanup(restarted.shutdown)
        with patch("bandscope.builtin.updates.service.is_frozen_build", return_value=True):
            restarted._storage_ready({})
            restarted._cleanup_thread.join(timeout=2)
        self.assertFalse(path.parent.exists())
        self.assertNotIn("pending_package_cleanup", self.store.all())

    def test_plugin_retry_revalidates_marker_identity_content_and_initial_completeness(self):
        entry, mapping = self._signed_entry()
        service = self._service(FakeOpener(mapping))
        self.addCleanup(service.shutdown)
        for mode in ("marker", "identity", "content", "missing"):
            with self.subTest(mode=mode):
                result = service.download_official_package(entry)
                path = Path(result["path"])
                signature = Path(result["signature_path"])
                if mode == "missing":
                    signature.unlink()
                with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
                    service._package_installed({"download_id": result["download_id"]})
                if mode == "marker":
                    (path.parent / "download.json").write_text("{}")
                elif mode == "identity":
                    path.rename(path.with_suffix(".previous"))
                    path.write_bytes(self.package_bytes)
                elif mode == "content":
                    signature.write_bytes(b"replacement")
                service._retry_packages()
                self.assertTrue(path.is_file())
                self.assertTrue(signature.exists() or mode == "missing")

    def test_matelab_official_package_uses_named_assets_and_keeps_changed_signature(self):
        entry, mapping = self._signed_entry()
        named = {url.rsplit("/", 1)[-1]: data for url, data in mapping.items()}
        requested = []

        def open_asset(name, *, expected_size, expected_sha256):
            requested.append(name)
            self.assertEqual(expected_size, len(named[name]))
            self.assertEqual(expected_sha256, sha256_hex(named[name]))
            return FakeResponse(named[name], "https://eln.iphy.ac.cn:61262/test")

        service = UpdateService(self.ctx, cache_dir=self.cache_dir, trusted_keys=self.keys,
                                matelab_client_factory=lambda _: SimpleNamespace(open_asset=open_asset))
        service.set_source(SOURCE_MATELAB)
        result = service.download_official_package(entry)
        self.assertTrue(result["ok"], result)
        self.assertEqual(requested, [PACKAGE_NAME, PACKAGE_NAME + ".sig"])
        path = Path(result["path"])
        signature = Path(result["signature_path"])
        signature.write_bytes(b"modified")
        service._package_installed({"download_id": result["download_id"]})
        self.assertTrue(path.exists())
        self.assertEqual(signature.read_bytes(), b"modified")

    def test_explicit_target_preserves_existing_signature_and_partial_on_failure(self):
        entry, mapping = self._signed_entry()
        service = self._service(FakeOpener(mapping))
        folder = self.root / "outside"
        folder.mkdir()
        path = folder / PACKAGE_NAME
        signature = trust.sidecar_path(path)
        partial = folder / (PACKAGE_NAME + ".part")
        signature.write_bytes(b"unrelated")
        partial.write_bytes(b"preserve")
        self.assertFalse(service.download_official_package(entry, target_dir=str(folder))["ok"])
        self.assertFalse(path.exists())
        self.assertEqual(signature.read_bytes(), b"unrelated")
        self.assertEqual(partial.read_bytes(), b"preserve")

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
