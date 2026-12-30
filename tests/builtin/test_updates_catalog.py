# -*- coding: utf-8 -*-
"""builtin.updates 目录解析、验签、版本选择、缓存与下载测试。"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from bandscope.builtin.updates import catalog, trust
from bandscope.builtin.updates.catalog import (
    STATUS_INCOMPATIBLE,
    STATUS_INSTALLABLE,
    STATUS_NOT_IN_CATALOG,
    STATUS_UPDATE_AVAILABLE,
    STATUS_UP_TO_DATE,
    CatalogClient,
    CatalogError,
    cached_verified_at,
    load_catalog,
    match_catalog_entry,
    parse_catalog,
    read_cached_catalog,
    store_cached_catalog,
)
from tests.builtin.test_updates_support import (
    GITHUB_ASSET_BASE,
    TEST_KEY_ID,
    FakeCatalogClient,
    FakeOpener,
    FakeReleaseClient,
    make_asset,
    make_catalog_payload,
    make_entry,
    make_keys,
    make_release_for_catalog,
    sha256_hex,
    signed_catalog_bytes,
    write_signed_catalog,
)


class CatalogParseTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()

    def test_localized_catalog_metadata_prefers_language_then_english_then_original(self):
        record = make_entry(name="演示插件")
        record["notes"] = "原始说明"
        legacy = parse_catalog(make_catalog_payload([record])).entries[0]
        self.assertEqual(legacy.localized_name("de"), legacy.name)
        self.assertEqual(legacy.localized_notes("de"), legacy.notes)
        record["localized"] = {
            "de": {"name": "Beispiel", "notes": " "},
            "en": {"name": "Demo", "notes": "Usage"},
            "zh": {"name": "演示插件", "notes": "说明"},
        }
        entry = parse_catalog(make_catalog_payload([record])).entries[0]
        self.assertEqual(entry.localized_name("de"), "Beispiel")
        self.assertEqual(entry.localized_notes("de"), "Usage")
        self.assertEqual(entry.localized_notes("zh"), "说明")
        self.assertEqual(entry.localized_name("it"), "Demo")
        self.assertEqual((entry.name, entry.notes), ("演示插件", "原始说明"))
        record["localized"] = {"de": None, "en": {"name": 123}}
        invalid = parse_catalog(make_catalog_payload([record])).entries[0]
        self.assertEqual(invalid.localized_name("de"), legacy.name)

    def test_parses_well_formed_2_0_catalog(self):
        payload = make_catalog_payload(
            [
                make_entry("demo.alpha", "1.0.0", name="演示插件"),
                make_entry("demo.alpha", "1.1.0", requires_app=">=2.0.0,<3.0.0"),
            ],
            revision=4,
            host_apis=("2.0",),
        )
        catalog_obj = parse_catalog(payload)
        self.assertEqual(catalog_obj.schema, 1)
        self.assertEqual(catalog_obj.revision, 4)
        self.assertEqual(catalog_obj.host_version, "2.0.0")
        self.assertEqual(catalog_obj.host_api_versions, ("2.0",))
        self.assertEqual(len(catalog_obj.entries), 2)
        entry = catalog_obj.entries[0]
        self.assertEqual(entry.plugin_id, "demo.alpha")
        self.assertEqual(entry.name, "演示插件")
        self.assertEqual(entry.api_version, "2.0")
        self.assertEqual(entry.requires_app, ">=2.0.0,<3.0.0")
        self.assertFalse(entry.signed)
        self.assertEqual(len(catalog_obj.stable_versions("demo.alpha")), 2)

    def test_numeric_api_version_and_single_host_api_are_normalized(self):
        payload = make_catalog_payload(
            [make_entry(api_version=2.0)],
        )
        raw = json.loads(payload.decode("utf-8"))
        raw["host"] = {"app_version": "2.0.0", "api_version": 2}
        catalog_obj = parse_catalog(json.dumps(raw))
        self.assertEqual(catalog_obj.host_api_versions, ("2",))
        self.assertEqual(catalog_obj.entries[0].api_version, "2")

    def test_unknown_schema_is_refused(self):
        payload = make_catalog_payload([make_entry()], schema=2)
        with self.assertRaises(CatalogError):
            parse_catalog(payload)

    def test_untrusted_download_host_is_refused(self):
        entry = make_entry()
        entry["package"]["url"] = "http://evil.example.com/demo.bsplugin"
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([entry]))

    def test_oversized_package_is_refused(self):
        entry = make_entry()
        entry["package"]["size"] = catalog.MAX_PLUGIN_PACKAGE_BYTES + 1
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([entry]))

    def test_missing_digest_is_refused(self):
        entry = make_entry()
        entry["package"]["sha256"] = ""
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([entry]))

    def test_missing_host_declaration_is_refused(self):
        raw = json.loads(make_catalog_payload([make_entry()]).decode("utf-8"))
        raw["host"] = {"api_versions": ["2.0"]}
        with self.assertRaises(CatalogError):
            parse_catalog(json.dumps(raw))
        raw = json.loads(make_catalog_payload([make_entry()]).decode("utf-8"))
        raw["host"] = {"app_version": "2.0.0"}
        with self.assertRaises(CatalogError):
            parse_catalog(json.dumps(raw))

    def test_same_version_with_different_content_is_refused(self):
        first = make_entry("demo.plugin", "1.0.0", package_bytes=b"one")
        second = make_entry("demo.plugin", "1.0.0", package_bytes=b"two")
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([first, second]))

    def test_invalid_and_reserved_plugin_ids_are_refused(self):
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([make_entry("Bad ID")]))
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([make_entry("builtin.evil")]))

    def test_invalid_version_is_refused(self):
        with self.assertRaises(CatalogError):
            parse_catalog(make_catalog_payload([make_entry(version="not-a-version")]))


class CatalogSignatureTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.payload = make_catalog_payload([make_entry()], revision=2)
        self.path = Path(self.tmp.name) / catalog.CATALOG_FILENAME

    def test_signed_catalog_loads(self):
        write_signed_catalog(self.path, self.payload, self.key)
        loaded = load_catalog(self.path, trusted_keys=self.keys)
        self.assertEqual(loaded.revision, 2)

    def test_missing_signature_is_refused(self):
        self.path.write_bytes(self.payload)
        with self.assertRaises(CatalogError) as caught:
            load_catalog(self.path, trusted_keys=self.keys)
        self.assertIn("验签失败", str(caught.exception))

    def test_tampered_catalog_is_refused(self):
        write_signed_catalog(self.path, self.payload, self.key)
        self.path.write_bytes(self.payload.replace(b'"revision": 2', b'"revision": 9'))
        with self.assertRaises(CatalogError):
            load_catalog(self.path, trusted_keys=self.keys)

    def test_unknown_key_is_refused(self):
        write_signed_catalog(self.path, self.payload, self.key, key_id="unknown-key")
        with self.assertRaises(CatalogError):
            load_catalog(self.path, trusted_keys=self.keys)

    def test_purpose_prefix_separates_plugin_and_catalog(self):
        # 用插件用途签名写进目录 sidecar：目录验签必须拒绝
        self.path.write_bytes(self.payload)
        envelope = trust.build_signature(
            self.key, self.payload, purpose=trust.PURPOSE_PLUGIN, key_id=TEST_KEY_ID
        )
        trust.write_signature_sidecar(self.path, envelope)
        with self.assertRaises(CatalogError):
            load_catalog(self.path, trusted_keys=self.keys)

    def test_bad_sidecar_is_reported(self):
        self.path.write_bytes(self.payload)
        trust.sidecar_path(self.path).write_text("not-json", encoding="utf-8")
        with self.assertRaises(CatalogError):
            load_catalog(self.path, trusted_keys=self.keys)
        envelope = trust.build_signature(
            self.key, self.payload, purpose=trust.PURPOSE_CATALOG, key_id=TEST_KEY_ID
        ).to_payload()
        envelope["protocol"] = 99
        trust.sidecar_path(self.path).write_text(json.dumps(envelope), encoding="utf-8")
        with self.assertRaises(CatalogError):
            load_catalog(self.path, trusted_keys=self.keys)


class CatalogSelectionTests(unittest.TestCase):
    def _catalog(self, entries=None):
        return parse_catalog(make_catalog_payload(entries or []))

    def test_not_in_catalog(self):
        catalog_obj = self._catalog([make_entry("other.plugin", "1.0.0")])
        match = match_catalog_entry(catalog_obj, "demo.plugin", app_version="2.0.0")
        self.assertEqual(match.status, STATUS_NOT_IN_CATALOG)

    def test_installable_when_not_installed(self):
        catalog_obj = self._catalog(
            [make_entry("demo.plugin", "1.0.0"), make_entry("demo.plugin", "1.1.0")]
        )
        match = match_catalog_entry(catalog_obj, "demo.plugin", app_version="2.0.0")
        self.assertEqual(match.status, STATUS_INSTALLABLE)
        self.assertEqual(match.entry.version, "1.1.0")
        self.assertTrue(match.can_install)

    def test_update_available_only_for_higher_version(self):
        catalog_obj = self._catalog([make_entry("demo.plugin", "1.1.0")])
        match = match_catalog_entry(
            catalog_obj, "demo.plugin", installed_version="1.0.0", app_version="2.0.0"
        )
        self.assertEqual(match.status, STATUS_UPDATE_AVAILABLE)
        self.assertTrue(match.can_install)

    def test_no_downgrade_and_no_same_version_update(self):
        catalog_obj = self._catalog([make_entry("demo.plugin", "1.1.0")])
        same = match_catalog_entry(
            catalog_obj, "demo.plugin", installed_version="1.1.0", app_version="2.0.0"
        )
        self.assertEqual(same.status, STATUS_UP_TO_DATE)
        newer = match_catalog_entry(
            catalog_obj, "demo.plugin", installed_version="2.1.0", app_version="2.0.0"
        )
        self.assertEqual(newer.status, STATUS_UP_TO_DATE)

    def test_highest_compatible_stable_version_wins(self):
        catalog_obj = self._catalog(
            [
                make_entry("demo.plugin", "1.0.0"),
                make_entry("demo.plugin", "1.1.0"),
                make_entry("demo.plugin", "1.2.0", requires_app=">=3.0.0,<4.0.0"),
                make_entry("demo.plugin", "1.3.0", api_version="9.9"),
            ]
        )
        match = match_catalog_entry(catalog_obj, "demo.plugin", app_version="2.0.0")
        self.assertEqual(match.status, STATUS_INSTALLABLE)
        self.assertEqual(match.entry.version, "1.1.0")

    def test_prerelease_is_not_recommended(self):
        catalog_obj = self._catalog(
            [
                make_entry("demo.plugin", "1.0.0"),
                make_entry("demo.plugin", "1.5.0-beta.1"),
            ]
        )
        match = match_catalog_entry(catalog_obj, "demo.plugin", app_version="2.0.0")
        self.assertEqual(match.entry.version, "1.0.0")

    def test_incompatible_reports_reason(self):
        catalog_obj = self._catalog(
            [make_entry("demo.plugin", "1.0.0", requires_app=">=3.0.0,<4.0.0")]
        )
        match = match_catalog_entry(catalog_obj, "demo.plugin", app_version="2.0.0")
        self.assertEqual(match.status, STATUS_INCOMPATIBLE)
        self.assertIn("需要应用版本", match.reason)
        bad_api = self._catalog([make_entry("demo.plugin", "1.0.0", api_version="1.0")])
        match_api = match_catalog_entry(bad_api, "demo.plugin", app_version="2.0.0")
        self.assertEqual(match_api.status, STATUS_INCOMPATIBLE)
        self.assertIn("接口版本", match_api.reason)

    def test_future_host_api_set_is_respected(self):
        catalog_obj = parse_catalog(
            make_catalog_payload(
                [
                    make_entry("demo.plugin", "1.0.0"),
                    make_entry(
                        "demo.plugin",
                        "2.0.0",
                        requires_app=">=2.0.0,<3.0.0",
                        api_version="2.1",
                    ),
                ],
                host_version="2.0.0",
            )
        )
        # 以目录声明的目标宿主评估：未来宿主 2.5.0 支持 2.1
        match = match_catalog_entry(
            catalog_obj,
            "demo.plugin",
            installed_version="1.0.0",
            app_version="2.5.0",
            supported_apis=("2.0", "2.1"),
        )
        self.assertEqual(match.status, STATUS_UPDATE_AVAILABLE)
        self.assertEqual(match.entry.version, "2.0.0")

    def test_non_standard_local_version_is_not_compared(self):
        catalog_obj = self._catalog([make_entry("demo.plugin", "1.0.0")])
        match = match_catalog_entry(
            catalog_obj, "demo.plugin", installed_version="beta-2", app_version="2.0.0"
        )
        self.assertEqual(match.status, STATUS_INSTALLABLE)
        self.assertIn("非标准版本", match.reason)


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)

    def _store(self, revision: int):
        payload = make_catalog_payload([make_entry()], revision=revision)
        signature = signed_catalog_bytes(self.key, payload)
        catalog_obj = parse_catalog(payload)
        stored = store_cached_catalog(
            catalog_obj,
            payload,
            signature,
            directory=self.directory,
            verified_at="2026-12-16T01:02:03+00:00",
            trusted_keys=self.keys,
        )
        return stored, catalog_obj

    def test_round_trip(self):
        stored, catalog_obj = self._store(3)
        self.assertTrue(stored)
        self.assertTrue((self.directory / catalog.CATALOG_FILENAME).is_file())
        self.assertTrue(trust.sidecar_path(self.directory / catalog.CATALOG_FILENAME).is_file())
        loaded = read_cached_catalog(self.directory, trusted_keys=self.keys)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.revision, 3)
        self.assertEqual(cached_verified_at(self.directory), "2026-12-16T01:02:03+00:00")

    def test_hardlink_in_any_catalog_file_blocks_read_overwrite_and_source_change(self):
        from bandscope.builtin.updates.service import UpdateService
        from bandscope.builtin.updates.sources import SOURCE_MATELAB

        self._store(5)
        service = UpdateService(cache_dir=self.directory, trusted_keys=self.keys)
        files = catalog.checked_cache_files(self.directory)
        before = [path.read_bytes() for path in files]
        for path in files:
            with self.subTest(path=path.name):
                alias = self.directory / "unexpected"
                alias.hardlink_to(path)
                self.assertIsNone(read_cached_catalog(self.directory, trusted_keys=self.keys))
                self.assertEqual(cached_verified_at(self.directory), "")
                with self.assertRaises(OSError):
                    self._store(6)
                self.assertFalse(service.set_source_receipt(SOURCE_MATELAB).ok)
                self.assertEqual([item.read_bytes() for item in files], before)
                alias.unlink()

    def test_lower_revision_does_not_replace_the_cache(self):
        self.assertTrue(self._store(5)[0])
        stored_lower, _ = self._store(4)
        self.assertFalse(stored_lower)
        loaded = read_cached_catalog(self.directory, trusted_keys=self.keys)
        self.assertEqual(loaded.revision, 5)
        self.assertTrue(self._store(5)[0])
        self.assertTrue(self._store(6)[0])
        self.assertEqual(read_cached_catalog(self.directory, trusted_keys=self.keys).revision, 6)

    def test_corrupted_or_tampered_cache_reads_as_empty(self):
        self._store(2)
        path = self.directory / catalog.CATALOG_FILENAME
        original = path.read_bytes()
        path.write_bytes(b"not json")
        self.assertIsNone(read_cached_catalog(self.directory, trusted_keys=self.keys))
        path.write_bytes(original.replace(b'"revision": 2', b'"revision": 3'))
        self.assertIsNone(read_cached_catalog(self.directory, trusted_keys=self.keys))

    def test_cache_dir_follows_extension_root_isolation(self):
        import os

        old = os.environ.get("BANDSCOPE_EXTENSION_ROOT")
        try:
            os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(self.directory / "extensions")
            cache_dir = catalog.catalog_cache_dir(None)
            self.assertEqual(cache_dir.resolve(), (self.directory / "plugins").resolve())
        finally:
            if old is None:
                os.environ.pop("BANDSCOPE_EXTENSION_ROOT", None)
            else:
                os.environ["BANDSCOPE_EXTENSION_ROOT"] = old
        self.assertEqual(
            catalog.catalog_cache_dir(self.directory / "custom"),
            self.directory / "custom",
        )


class CatalogDownloadTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.payload = make_catalog_payload(
            [
                make_entry(
                    "demo.plugin",
                    "1.0.0",
                    package_bytes=b"SIGNED-PACKAGE-DATA",
                    signed=True,
                    private_key=self.key,
                )
            ],
            revision=1,
        )
        self.signature = signed_catalog_bytes(self.key, self.payload)

    def _client(self, opener):
        index_url = GITHUB_ASSET_BASE + "plugins-index.json"
        sig_url = GITHUB_ASSET_BASE + "plugins-index.json.sig"
        release = make_release_for_catalog(self.payload, self.signature)
        return CatalogClient(
            FakeReleaseClient(release),
            opener=opener,
            trusted_keys=self.keys,
        )

    def test_signed_catalog_fetches_and_verifies(self):
        index_url = GITHUB_ASSET_BASE + "plugins-index.json"
        sig_url = GITHUB_ASSET_BASE + "plugins-index.json.sig"
        opener = FakeOpener({index_url: self.payload, sig_url: self.signature})
        client = self._client(opener)
        fetched = client.fetch_catalog(destination_dir=Path(self.tmp.name) / "fetch")
        self.assertEqual(fetched.catalog.revision, 1)
        self.assertEqual(fetched.payload, self.payload)
        self.assertEqual(fetched.signature, self.signature)
        self.assertTrue(fetched.verified_at)
        self.assertEqual(len(opener.calls), 2)

    def test_catalog_is_persisted_in_data_but_staging_is_released_on_all_paths(self):
        from types import SimpleNamespace
        from bandscope.builtin.updates.service import UpdateService
        from bandscope.kernel.storage_paths import StoragePaths

        root = Path(self.tmp.name)
        storage = StoragePaths(root / "data", root / "cache")
        opener = FakeOpener({
            GITHUB_ASSET_BASE + "plugins-index.json": self.payload,
            GITHUB_ASSET_BASE + "plugins-index.json.sig": self.signature,
        })
        release = make_release_for_catalog(self.payload, self.signature)
        service = UpdateService(SimpleNamespace(get_service=lambda *a, **kw: storage),
                                github_client=FakeReleaseClient(release), trusted_keys=self.keys, opener=opener)
        self.assertTrue(service.fetch_official_catalog()["ok"])
        self.assertEqual(list((storage.cache / "tmp").iterdir()), [])
        target = storage.data / "plugins" / "plugins-index.json"
        self.assertEqual(target.read_bytes(), self.payload)
        opener.mapping[GITHUB_ASSET_BASE + "plugins-index.json.sig"] = b"bad"
        self.assertEqual(service.fetch_official_catalog()["origin"], "cache")
        self.assertEqual(list((storage.cache / "tmp").iterdir()), [])
        self.assertEqual(target.read_bytes(), self.payload)

    def test_tampered_catalog_signature_is_refused(self):
        index_url = GITHUB_ASSET_BASE + "plugins-index.json"
        sig_url = GITHUB_ASSET_BASE + "plugins-index.json.sig"
        wrong_signature = signed_catalog_bytes(
            self.key, self.payload.replace(b'"revision": 1', b'"revision": 2')
        )
        release = make_release_for_catalog(self.payload, wrong_signature)
        client = CatalogClient(
            FakeReleaseClient(release),
            opener=FakeOpener({index_url: self.payload, sig_url: wrong_signature}),
            trusted_keys=self.keys,
        )
        with self.assertRaises(CatalogError):
            client.fetch_catalog(destination_dir=Path(self.tmp.name) / "fetch")

    def test_digest_mismatch_on_catalog_download_is_refused(self):
        index_url = GITHUB_ASSET_BASE + "plugins-index.json"
        sig_url = GITHUB_ASSET_BASE + "plugins-index.json.sig"
        opener = FakeOpener({index_url: b"tampered", sig_url: self.signature})
        client = self._client(opener)
        with self.assertRaises(Exception):
            client.fetch_catalog(destination_dir=Path(self.tmp.name) / "mismatch")

    def test_signed_package_downloads_and_verifies(self):
        entry = parse_catalog(self.payload).entries[0]
        package_url = entry.package.url
        signature_url = entry.signature.url
        opener = FakeOpener(
            {
                package_url: b"SIGNED-PACKAGE-DATA",
                signature_url: (Path(self.tmp.name) / "packages")  # placeholder replaced below
            }
        )
        # 重新读取签名资产内容（由 make_entry 生成）
        package_entry = make_entry(
            "demo.plugin",
            "1.0.0",
            package_bytes=b"SIGNED-PACKAGE-DATA",
            signed=True,
            private_key=self.key,
        )
        signature_bytes = json.dumps(
            {
                "protocol": trust.SIGNATURE_PROTOCOL,
                "key_id": TEST_KEY_ID,
                "algorithm": trust.ALGORITHM_ED25519,
                "signature": __import__("base64").b64encode(
                    trust.build_signature(
                        self.key,
                        b"SIGNED-PACKAGE-DATA",
                        purpose=trust.PURPOSE_PLUGIN,
                        key_id=TEST_KEY_ID,
                    ).signature
                ).decode("ascii"),
            },
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8") + b"\n"
        opener = FakeOpener(
            {package_url: b"SIGNED-PACKAGE-DATA", signature_url: signature_bytes}
        )
        client = self._client(FakeOpener({}))
        client._opener = opener
        downloaded = client.download_package(entry, Path(self.tmp.name) / "packages")
        self.assertTrue(downloaded.verified)
        self.assertEqual(downloaded.path.read_bytes(), b"SIGNED-PACKAGE-DATA")
        self.assertEqual(downloaded.sha256, sha256_hex(b"SIGNED-PACKAGE-DATA"))
        self.assertTrue(trust.sidecar_path(downloaded.path).is_file())

    def test_digest_mismatch_leaves_nothing_behind(self):
        entry = parse_catalog(self.payload).entries[0]
        bad_data = b"TAMPERED-PACKAGE!"
        wrong_bytes = b"X" * len(b"SIGNED-PACKAGE-DATA")
        opener = FakeOpener({entry.package.url: wrong_bytes})
        client = self._client(FakeOpener({}))
        client._opener = opener
        with self.assertRaises(Exception):
            client.download_package(entry, Path(self.tmp.name) / "bad")
        leftovers = list((Path(self.tmp.name) / "bad").glob("*"))
        self.assertEqual(leftovers, [])

    def test_tampered_package_signature_is_refused_and_removed(self):
        entry = parse_catalog(self.payload).entries[0]
        # 目录声明的内容被篡改后的包替换：摘要不匹配会先在 save_stream 拒绝；
        # 这里改为构造摘要匹配但签名不符的包，验证验签失败后清理文件。
        good_bytes = b"SIGNED-PACKAGE-DATA"
        wrong_signature = (
            json.dumps(
                trust.build_signature(
                    self.key,
                    b"DIFFERENT-CONTENT",
                    purpose=trust.PURPOSE_PLUGIN,
                    key_id=TEST_KEY_ID,
                ).to_payload(),
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        forged_entry_dict = make_entry(
            "demo.plugin", "1.0.0", package_bytes=good_bytes
        )
        # 签名资产自身的名字/大小/摘要与下载内容一致，但签名并不针对该包内容。
        forged_entry_dict["signature"] = make_asset(
            "demo.plugin-1.0.0.bsplugin.sig", wrong_signature
        )
        forged_entry = parse_catalog(
            make_catalog_payload([forged_entry_dict])
        ).entries[0]
        opener = FakeOpener(
            {
                forged_entry.package.url: good_bytes,
                forged_entry.signature.url: wrong_signature,
            }
        )
        client = self._client(FakeOpener({}))
        client._opener = opener
        folder = Path(self.tmp.name) / "forged"
        with self.assertRaises(CatalogError) as caught:
            client.download_package(forged_entry, folder)
        self.assertIn("验签失败", str(caught.exception))
        self.assertEqual(list(folder.glob("*")), [])

    def test_named_source_is_used_when_available(self):
        class _NamedSource:
            source_label = "MatElab"
            fetch_latest_release = None  # 由 CatalogClient 检测缺省

            def __init__(self, payload, signature):
                self.payload = payload
                self.signature = signature
                self.opened = []

            def fetch_catalog_release(self):
                return make_release_for_catalog(self.payload, self.signature)

            def open_asset(self, name, *, expected_size=0, expected_sha256=""):
                self.opened.append(name)
                if name == "plugins-index.json":
                    return io.BytesIO(self.payload)
                if name == "plugins-index.json.sig":
                    return io.BytesIO(self.signature)
                raise AssertionError(f"unexpected asset {name}")

        source = _NamedSource(self.payload, self.signature)
        client = CatalogClient(source, trusted_keys=self.keys)
        fetched = client.fetch_catalog(destination_dir=Path(self.tmp.name) / "named")
        self.assertEqual(fetched.catalog.revision, 1)
        self.assertEqual(
            source.opened, ["plugins-index.json", "plugins-index.json.sig"]
        )
        self.assertEqual(client.source_label, "MatElab")

    def test_missing_catalog_asset_or_signature_is_reported(self):
        release = make_release_for_catalog(self.payload, self.signature)
        only_index = release.__class__(
            version=release.version,
            tag_name=release.tag_name,
            title=release.title,
            notes=release.notes,
            page_url=release.page_url,
            published_at=release.published_at,
            assets=(release.assets[0],),
        )
        client = CatalogClient(FakeReleaseClient(only_index), trusted_keys=self.keys)
        with self.assertRaises(CatalogError) as caught:
            client.fetch_catalog(destination_dir=Path(self.tmp.name) / "missing")
        self.assertIn("签名文件", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
