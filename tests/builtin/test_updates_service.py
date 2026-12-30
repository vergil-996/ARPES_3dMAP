# -*- coding: utf-8 -*-
"""builtin.updates 更新服务、来源切换、官方目录缓存、升级评估与设置页测试。"""
from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication, QDialogButtonBox, QLabel

from bandscope.app_metadata import APP_VERSION
from bandscope.builtin.updates import catalog, trust
from bandscope.builtin.updates.catalog import (
    FetchedCatalog,
    parse_catalog,
    read_cached_catalog,
    cached_verified_at,
)
from bandscope.builtin.updates.matelab_source import MatelabCredentials
from bandscope.builtin.updates.service import (
    FAILURE_SNOOZE_SETTING,
    LAST_CHECK_SETTING,
    MATELAB_PASSWORD_SETTING,
    MATELAB_USERNAME_SETTING,
    UpdateService,
)
from bandscope.builtin.updates.sources import SOURCE_MATELAB, SOURCE_SETTING
from bandscope.builtin.updates.update_service import (
    ReleaseAsset,
    ReleaseInfo,
    SemanticVersion,
    UpdateCheckResult,
)
from bandscope.builtin.updates.upgrade import (
    IMPACT_OK,
    IMPACT_PAUSED,
    IMPACT_UNKNOWN,
    IMPACT_UPDATE,
    InstalledPluginView,
    evaluate_upgrade,
    format_impact,
)
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, CORE_UPDATES, EXT_SETTINGS_PAGES
from tests.support.plugin2_harness import HarnessKernel, HarnessSettingsStore

from tests.builtin.test_shell_slots import _shell_plugin, make_harness_kernel
from tests.builtin.test_updates_support import (
    TEST_KEY_ID,
    FakeCatalogClient,
    make_catalog_payload,
    make_entry,
    make_keys,
    signed_catalog_bytes,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
UPDATES_DIR = REPO_ROOT / "bandscope" / "builtin" / "updates"


class _DummyCtx:
    def __init__(self, store):
        self._store = store
        self.logger = logging.getLogger("test.updates")
        self.events = []

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        self.events.append((topic, dict(payload)))


class _FakeGithubClient:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def check_for_update(self, current_version, flavor):
        self.calls.append((current_version, flavor))
        if self.error is not None:
            raise self.error
        return self.result


def _check_result(*, update: bool):
    current = SemanticVersion.parse("1.28.0")
    if not update:
        release = ReleaseInfo(
            version=SemanticVersion.parse("1.28.0"),
            tag_name="v1.28.0",
            title="BandScope 1.28.0",
            notes="",
            page_url="https://github.com/example/bandscope/releases/tag/v1.28.0",
            published_at="",
            assets=(),
        )
        return UpdateCheckResult(current, release, None)
    release = ReleaseInfo(
        version=SemanticVersion.parse("2.0.0"),
        tag_name="v2.0.0",
        title="BandScope 2.0.0",
        notes="全面插件化",
        page_url="https://github.com/example/bandscope/releases/tag/v2.0.0",
        published_at="2026-12-16T00:00:00Z",
        assets=(),
    )
    installer = ReleaseAsset(
        name="BandScope-2.0.0-Windows-x64-CPU-Setup.exe",
        download_url="https://github.com/example/bandscope/releases/download/v2.0.0/BandScope-2.0.0-Windows-x64-CPU-Setup.exe",
        size=1234,
        sha256="a" * 64,
    )
    return UpdateCheckResult(current, release, installer)


class UpdatesManifestAndPluginTests(unittest.TestCase):
    def test_plugin_json_is_protocol_v2_core_provider(self):
        data = json.loads((UPDATES_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], 2)
        self.assertEqual(data["id"], "builtin.updates")
        self.assertEqual(data["api_version"], "2.0")
        self.assertEqual(data["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(data["entry_point"], "entry:UpdatesPlugin")
        services = {item["service_id"]: item for item in data["provides_services"]}
        self.assertIn("core.updates", services)
        self.assertEqual(services["core.updates"]["role"], "core_provider")
        self.assertIn("builtin.updates:settings", data["contributes"]["settings_pages"])

    def test_plugin_activation_registers_service_and_settings_page(self):
        from bandscope.builtin.updates.entry import UpdatesPlugin
        from bandscope.contracts.plugin import BandScopePlugin
        from bandscope.contracts.ui import SettingsPageSpec

        self.assertTrue(issubclass(UpdatesPlugin, BandScopePlugin))
        kernel = HarnessKernel()
        instance = kernel.activate(UpdatesPlugin(), plugin_id="builtin.updates", version="2.0.0")
        try:
            service = kernel.service(CORE_UPDATES)
            self.assertIsNotNone(service)
            self.assertTrue(service.health_check())
            self.assertEqual(service.current_source(), "github")
            self.assertEqual(tuple(service.available_sources()), ("github", "matelab"))
            self.assertEqual(service.source_labels()["matelab"], "MatElab 实验记录本（所内）")
            specs = list(kernel.contributions(EXT_SETTINGS_PAGES))
            spec = next(s for s in specs if isinstance(s, SettingsPageSpec))
            self.assertEqual(spec.page_id, "builtin.updates:settings")
            self.assertEqual(spec.title, "更新设置")
            self.assertEqual(spec.category, "anchor:settings.updates")
        finally:
            instance.deactivate()
            kernel.shutdown()
        self.assertFalse(service.health_check())


class UpdateServiceCoreTests(unittest.TestCase):
    def setUp(self):
        self.store = HarnessSettingsStore()
        self.ctx = _DummyCtx(self.store)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _service(self, *, github=None, **kwargs):
        return UpdateService(
            self.ctx,
            app_version="1.28.0",
            flavor="CPU",
            cache_dir=Path(self.tmp.name) / "cache",
            github_client=github,
            **kwargs,
        )

    def test_source_defaults_and_persistence(self):
        service = self._service()
        self.assertEqual(service.current_source(), "github")
        self.assertEqual(tuple(service.available_sources()), ("github", "matelab"))
        self.assertEqual(service.set_source("matelab"), "matelab")
        self.assertEqual(self.store.get(SOURCE_SETTING), "matelab")
        self.assertEqual(service.current_source(), "matelab")
        self.assertEqual(
            self.ctx.events[-1], ("builtin.updates.source_changed", {"source": "matelab"})
        )
        # 未知来源归一化回默认源
        self.assertEqual(service.set_source("unknown"), "github")
        self.assertEqual(service.current_source(), "github")
        # 新实例读取同一存储时恢复来源选择
        again = self._service()
        self.assertEqual(again.current_source(), "github")

    def test_matelab_credentials_round_trip_and_clear(self):
        service = self._service()
        receipt = service.save_settings("matelab", MatelabCredentials("alice", "s3cret"))
        self.assertTrue(receipt.ok)
        self.assertEqual(self.store.get(SOURCE_SETTING), "matelab")
        self.assertEqual(self.store.get(MATELAB_USERNAME_SETTING), "alice")
        encoded = self.store.get(MATELAB_PASSWORD_SETTING)
        self.assertNotEqual(encoded, "s3cret")
        credentials = service.stored_matelab_credentials()
        self.assertEqual((credentials.username, credentials.password), ("alice", "s3cret"))
        # 重启后仍可读到账号与来源
        restarted = self._service()
        self.assertEqual(restarted.current_source(), "matelab")
        self.assertEqual(restarted.stored_matelab_credentials(), credentials)
        # 切回 GitHub 并保留账号
        service.save_settings("github", credentials)
        self.assertEqual(service.current_source(), "github")
        self.assertEqual(service.stored_matelab_credentials(), credentials)
        # 清除账号
        service.save_settings("github", None)
        self.assertIsNone(service.stored_matelab_credentials())
        self.assertIsNone(self.store.get(MATELAB_USERNAME_SETTING))
        self.assertIsNone(self.store.get(MATELAB_PASSWORD_SETTING))

    def test_check_for_update_available(self):
        github = _FakeGithubClient(result=_check_result(update=True))
        service = self._service(github=github)
        payload = service.check_for_update()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["code"], "ok")
        self.assertEqual(payload["source"], "github")
        self.assertEqual(payload["source_label"], "GitHub（默认）")
        self.assertTrue(payload["update_available"])
        self.assertEqual(payload["current_version"], "1.28.0")
        self.assertEqual(payload["latest_version"], "2.0.0")
        self.assertEqual(payload["release"]["tag_name"], "v2.0.0")
        self.assertEqual(payload["release"]["notes"], "全面插件化")
        self.assertEqual(payload["installer"]["name"], "BandScope-2.0.0-Windows-x64-CPU-Setup.exe")
        self.assertEqual(payload["installer"]["size"], 1234)
        self.assertEqual(payload["flavor"], "CPU")
        self.assertEqual(github.calls, [("1.28.0", "CPU")])
        self.assertTrue(self.store.get(LAST_CHECK_SETTING))

    def test_check_for_update_no_update_and_failure(self):
        service = self._service(github=_FakeGithubClient(result=_check_result(update=False)))
        payload = service.check_for_update()
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["update_available"])
        self.assertIsNone(payload["installer"])

        failing = self._service(
            github=_FakeGithubClient(error=RuntimeError("无法连接 GitHub 更新服务：测试"))
        )
        payload = failing.check_for_update()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "update_check_failed")
        self.assertIn("无法连接 GitHub 更新服务", payload["message"])
        self.assertFalse(payload["update_available"])
        self.assertTrue(failing._settings.value(LAST_CHECK_SETTING, ""))

    def test_check_for_update_matelab_uses_credentials_provider(self):
        calls = []

        class _FakeMatelab:
            def __init__(self, provider):
                self.provider = provider

            def check_for_update(self, current_version, flavor):
                credentials = self.provider()
                calls.append((credentials.username, credentials.password, current_version, flavor))
                return _check_result(update=True)

        service = self._service(
            matelab_client_factory=lambda provider: _FakeMatelab(provider)
        )
        service.save_settings("matelab", MatelabCredentials("alice", "pw"))
        payload = service.check_for_update()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source"], "matelab")
        self.assertEqual(payload["source_label"], "MatElab 实验记录本（所内）")
        self.assertEqual(calls, [("alice", "pw", "1.28.0", "CPU")])

    def test_matelab_check_and_download_reuse_the_same_client(self):
        created = []

        class _FakeMatelab:
            def __init__(self, provider, opener=None):
                self.provider = provider
                self.downloads = []
                created.append(self)

            def check_for_update(self, current_version, flavor):
                return _check_result(update=True)

            def download_installer(self, asset, destination_dir=None, *, progress=None):
                self.downloads.append(asset.name)
                target = Path(destination_dir) / asset.name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"installer")
                return target, asset.sha256

        with patch("bandscope.builtin.updates.service.MatelabReleaseClient", _FakeMatelab):
            service = self._service()
            service.save_settings(SOURCE_MATELAB, MatelabCredentials("alice", "pw"))
            payload = service.check_for_update()
            result = service.download_installer(
                payload["installer"], destination_dir=Path(self.tmp.name) / "downloads"
            )
        self.assertTrue(payload["ok"], payload)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].downloads, ["BandScope-2.0.0-Windows-x64-CPU-Setup.exe"])

    def test_automatic_check_interval_and_snooze(self):
        service = self._service(github=_FakeGithubClient(result=_check_result(update=False)))
        self.assertTrue(service.automatic_check_due())
        service.check_for_update()
        now = datetime.now(timezone.utc)
        self.assertFalse(service.automatic_check_due(now + timedelta(hours=1)))
        self.assertTrue(service.automatic_check_due(now + timedelta(hours=13)))
        self.assertFalse(service._snooze_active(FAILURE_SNOOZE_SETTING, now=now))
        service.snooze_for(FAILURE_SNOOZE_SETTING, timedelta(days=3), now=now)
        self.assertTrue(service._snooze_active(FAILURE_SNOOZE_SETTING, now=now + timedelta(days=1)))
        self.assertFalse(service._snooze_active(FAILURE_SNOOZE_SETTING, now=now + timedelta(days=4)))

    def test_health_check_and_shutdown(self):
        service = self._service()
        self.assertTrue(service.health_check())
        service.shutdown()
        self.assertFalse(service.health_check())


class UpdateCatalogServiceTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()
        self.store = HarnessSettingsStore()
        self.ctx = _DummyCtx(self.store)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache_dir = Path(self.tmp.name) / "plugins"
        self.payload = make_catalog_payload(
            [
                make_entry("demo.plugin", "1.0.0", name="演示插件"),
                {**make_entry("demo.plugin", "1.1.0", name="演示插件", signed=True, private_key=self.key),
                 "localized": {"de": {"name": "Beispiel", "notes": "Beschreibung"}}},
                make_entry(
                    "other.plugin",
                    "1.0.0",
                    requires_app=">=3.0.0,<4.0.0",
                    name="不兼容插件",
                ),
                make_entry(
                    "badapi.plugin",
                    "1.0.0",
                    api_version="1.0",
                    name="旧接口插件",
                ),
            ],
            revision=1,
            generated_at="2026-12-16T09:00:00+00:00",
        )
        self.signature = signed_catalog_bytes(self.key, self.payload)
        self.fetched = FetchedCatalog(
            catalog=parse_catalog(self.payload),
            payload=self.payload,
            signature=self.signature,
            verified_at="2026-12-16T10:00:00+00:00",
        )

    def _service(self, *, cache_dir=None, factory=None, **kwargs):
        return UpdateService(
            self.ctx,
            app_version="1.28.0",
            flavor="CPU",
            cache_dir=cache_dir if cache_dir is not None else self.cache_dir,
            trusted_keys=self.keys,
            catalog_client_factory=factory or (lambda *_args: FakeCatalogClient(self.fetched)),
            **kwargs,
        )

    def test_stale_generation_cache_is_ignored_for_upgrade_impact(self):
        legacy_payload = make_catalog_payload(
            [make_entry("demo.plugin", "1.1.0", name="演示插件")],
            revision=1,
            host_version="1.27.0",
            host_apis=("1", "2", "3", "5"),
        )
        legacy = FetchedCatalog(
            catalog=parse_catalog(legacy_payload),
            payload=legacy_payload,
            signature=signed_catalog_bytes(self.key, legacy_payload),
            verified_at="2026-12-16T10:00:00+00:00",
        )
        service = self._service(factory=lambda *_args: FakeCatalogClient(legacy))
        service.fetch_official_catalog(installed_versions={})
        service._catalog_client_factory = lambda *_args: FakeCatalogClient(error=RuntimeError("断网"))
        result = service.evaluate_plugin_impact(
            "2.0.0",
            installed=(
                InstalledPluginView(
                    plugin_id="demo.plugin",
                    name="演示插件",
                    version="1.0.0",
                    requires_app=">=2.0.0,<3.0.0",
                    api_version="2.0",
                ),
            ),
        )
        self.assertTrue(result["ok"])
        self.assertFalse(result["catalog_available"])
        self.assertIn("不是同一大版本", result["catalog_error"])
        self.assertEqual(result["report"].items[0].category, IMPACT_UNKNOWN)

    def test_same_generation_cache_is_still_used_for_upgrade_impact(self):
        service = self._service()
        service.fetch_official_catalog(installed_versions={})
        service._catalog_client_factory = lambda *_args: FakeCatalogClient(error=RuntimeError("断网"))
        result = service.evaluate_plugin_impact(
            "2.0.0",
            installed=(
                InstalledPluginView(
                    plugin_id="demo.plugin",
                    name="演示插件",
                    version="1.0.0",
                    requires_app=">=2.0.0,<3.0.0",
                    api_version="2.0",
                ),
            ),
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["catalog_available"])

    def test_fetch_catalog_caches_and_computes_matches(self):
        service = self._service()
        result = service.fetch_official_catalog(
            installed_versions={"demo.plugin": "1.0.0", "installed.only": "1.0.0"}
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["code"], "ok")
        self.assertEqual(result["origin"], "network")
        self.assertEqual(result["verified_at"], self.fetched.verified_at)
        self.assertEqual(result["source"], "github")
        self.assertEqual(result["source_label"], "GitHub（默认）")
        self.assertEqual(result["host_version"], "2.0.0")
        self.assertEqual(result["revision"], 1)
        by_id = {row["plugin_id"]: row for row in result["entries"]}
        self.assertEqual(
            set(by_id),
            {"demo.plugin", "other.plugin", "badapi.plugin", "installed.only"},
        )
        demo = by_id["demo.plugin"]
        self.assertEqual(demo["status"], "update_available")
        self.assertEqual(demo["version"], "1.1.0")
        self.assertTrue(demo["can_install"])
        self.assertTrue(demo["signed"])
        self.assertEqual(demo["name"], "演示插件")
        self.assertEqual(demo["localized"]["de"], {"name": "Beispiel", "notes": "Beschreibung"})
        self.assertEqual(demo["requires_app"], ">=2.0.0,<3.0.0")
        self.assertIn("可更新：1.0.0 → 1.1.0", demo["status_text"])
        other = by_id["other.plugin"]
        self.assertEqual(other["status"], "incompatible")
        self.assertFalse(other["can_install"])
        self.assertIn("不兼容：", other["status_text"])
        badapi = by_id["badapi.plugin"]
        self.assertEqual(badapi["status"], "incompatible")
        self.assertIn("接口版本", badapi["reason"])
        only = by_id["installed.only"]
        self.assertEqual(only["status"], "not_in_catalog")
        self.assertEqual(only["version"], "")
        self.assertIn("官方目录中没有此插件", only["status_text"])

        # 缓存落盘且可验签读回
        cache_file = self.cache_dir / catalog.CATALOG_FILENAME
        self.assertTrue(cache_file.is_file())
        self.assertTrue(trust.sidecar_path(cache_file).is_file())
        loaded = read_cached_catalog(self.cache_dir, trusted_keys=self.keys)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.revision, 1)
        self.assertEqual(cached_verified_at(self.cache_dir), self.fetched.verified_at)

    def test_refresh_false_reads_cache_without_network(self):
        service = self._service()
        service.fetch_official_catalog(installed_versions={})
        calls = {"count": 0}

        def _factory(*_args):
            calls["count"] += 1
            raise AssertionError("refresh=False 不应访问网络")

        service._catalog_client_factory = _factory
        result = service.fetch_official_catalog(installed_versions={}, refresh=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["origin"], "cache")
        self.assertEqual(calls["count"], 0)
        self.assertEqual(len(result["entries"]), 3)

    def test_network_failure_falls_back_to_verified_cache(self):
        service = self._service()
        service.fetch_official_catalog(installed_versions={})
        service._catalog_client_factory = lambda *_args: FakeCatalogClient(
            error=RuntimeError("插件目录验签失败：模拟")
        )
        result = service.fetch_official_catalog(installed_versions={}, refresh=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["origin"], "cache")
        self.assertEqual(result["revision"], 1)
        self.assertIn("无法获取官方目录", result["message"])
        self.assertIn("插件目录验签失败", result["message"])
        self.assertEqual(len(result["entries"]), 3)

    def test_failure_without_cache_reports_unavailable(self):
        empty_cache = Path(self.tmp.name) / "empty-cache"
        service = self._service(
            cache_dir=empty_cache,
            factory=lambda *_args: FakeCatalogClient(error=RuntimeError("断网了")),
        )
        result = service.fetch_official_catalog(installed_versions={})
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "catalog_unavailable")
        self.assertIn("断网了", result["message"])
        self.assertEqual(result["entries"], [])
        self.assertEqual(result["origin"], "")

        no_refresh = service.fetch_official_catalog(installed_versions={}, refresh=False)
        self.assertFalse(no_refresh["ok"])
        self.assertIn("尚未获取官方目录", no_refresh["message"])

    def test_lower_revision_does_not_replace_newer_cache(self):
        newer_payload = make_catalog_payload(
            [make_entry("demo.plugin", "1.1.0", signed=True, private_key=self.key)],
            revision=5,
        )
        newer = FetchedCatalog(
            catalog=parse_catalog(newer_payload),
            payload=newer_payload,
            signature=signed_catalog_bytes(self.key, newer_payload),
            verified_at="2026-12-16T12:00:00+00:00",
        )
        service = self._service(factory=lambda *_args: FakeCatalogClient(newer))
        first = service.fetch_official_catalog(installed_versions={})
        self.assertEqual(first["origin"], "network")
        self.assertEqual(first["revision"], 5)

        older_payload = make_catalog_payload(
            [make_entry("demo.plugin", "1.0.0")], revision=4
        )
        older = FetchedCatalog(
            catalog=parse_catalog(older_payload),
            payload=older_payload,
            signature=signed_catalog_bytes(self.key, older_payload),
            verified_at="2026-12-16T11:00:00+00:00",
        )
        service._catalog_client_factory = lambda *_args: FakeCatalogClient(older)
        second = service.fetch_official_catalog(installed_versions={})
        self.assertEqual(second["revision"], 5)
        self.assertEqual(second["origin"], "cache")
        self.assertIn("本机缓存修订号更高", second["message"])
        loaded = read_cached_catalog(self.cache_dir, trusted_keys=self.keys)
        self.assertEqual(loaded.revision, 5)


class UpgradeAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.key, self.keys = make_keys()
        self.catalog = parse_catalog(
            make_catalog_payload(
                [
                    make_entry("probe.plugin", "1.1.0"),
                    make_entry(
                        "blocked.plugin",
                        "1.0.0",
                        requires_app=">=3.0.0,<4.0.0",
                    ),
                ]
            )
        )

    def test_categories_summary_and_format(self):
        views = [
            InstalledPluginView(
                plugin_id="probe.plugin",
                name="探针插件",
                version="1.0.0",
                requires_app=">=2.0.0,<3.0.0",
                api_version="2.0",
            ),
            InstalledPluginView(
                plugin_id="blocked.plugin",
                name="受阻插件",
                version="1.0.0",
                requires_app=">=3.0.0,<4.0.0",
                api_version="2.0",
            ),
            InstalledPluginView(
                plugin_id="unknown.plugin",
                name="未知插件",
                version="0.1.0",
            ),
            InstalledPluginView(
                plugin_id="disabled.plugin",
                name="停用插件",
                version="1.0.0",
                enabled=False,
            ),
            InstalledPluginView(
                plugin_id="pending.plugin",
                name="待卸载插件",
                version="1.0.0",
                requires_app=">=2.0.0,<3.0.0",
                api_version="2.0",
                pending_removal=True,
            ),
        ]
        report = evaluate_upgrade(views, self.catalog, target_version="2.0.0")
        self.assertTrue(report.catalog_available)
        self.assertEqual(report.target_version, "2.0.0")
        by_id = {item.plugin_id: item for item in report.items}
        self.assertEqual(set(by_id), {"probe.plugin", "blocked.plugin", "unknown.plugin"})
        self.assertEqual(by_id["probe.plugin"].category, IMPACT_UPDATE)
        self.assertEqual(by_id["probe.plugin"].target_version, "1.1.0")
        self.assertEqual(by_id["blocked.plugin"].category, IMPACT_PAUSED)
        self.assertIn("需要应用版本", by_id["blocked.plugin"].reason)
        self.assertEqual(by_id["unknown.plugin"].category, IMPACT_UNKNOWN)
        self.assertTrue(report.has_blocking)
        lines = report.summary_lines()
        self.assertTrue(any("升级后暂停加载" in line and "受阻插件" in line for line in lines))
        self.assertTrue(any("存在匹配更新" in line for line in lines))
        text = format_impact(report)
        self.assertTrue(text.startswith("升级后部分插件会被暂停加载。"))
        self.assertIn("探针插件", text)

    def test_offline_catalog_marks_everything_unknown(self):
        views = [
            InstalledPluginView(
                plugin_id="probe.plugin",
                name="探针插件",
                version="1.0.0",
                requires_app=">=2.0.0,<3.0.0",
                api_version="2.0",
            )
        ]
        report = evaluate_upgrade(views, None, target_version="2.0.0")
        self.assertFalse(report.catalog_available)
        self.assertTrue(report.has_blocking)
        self.assertEqual(report.items[0].category, IMPACT_UNKNOWN)
        self.assertIn("没有可用的官方插件目录", report.notes[0])
        self.assertEqual(format_impact(report).splitlines()[0], "升级后部分插件会被暂停加载。")
        empty = evaluate_upgrade([], None, target_version="2.0.0")
        self.assertEqual(format_impact(empty), "本机没有已启用的插件，升级不会影响插件。")

    def test_ok_up_to_date_and_mapping_inputs(self):
        views = [
            {
                "plugin_id": "probe.plugin",
                "name": "探针插件",
                "version": "2.0.0",
                "requires_app": ">=2.0.0,<3.0.0",
                "api_version": "2.0",
            },
            {
                "plugin_id": "local.only",
                "name": "本地插件",
                "version": "1.0.0",
                "requires_app": ">=2.0.0,<3.0.0",
                "api_version": "2.0",
            },
        ]
        report = evaluate_upgrade(views, self.catalog, target_version="2.0.0")
        by_id = {item.plugin_id: item for item in report.items}
        self.assertEqual(by_id["probe.plugin"].category, IMPACT_OK)
        self.assertEqual(by_id["local.only"].category, IMPACT_OK)
        self.assertFalse(report.has_blocking)

    def test_legacy_manager_style_input_is_supported(self):
        class _Manifest:
            def __init__(self, name, requires_app, api_version):
                self.name = name
                self.requires_app = requires_app
                self.api_version = api_version

        class _Record:
            origin = "installed"
            plugin_id = "probe.plugin"
            version = "1.0.0"
            enabled = True
            pending_removal = False

        class _Manager:
            def plugins(self):
                return [_Record()]

            def installed_manifest(self, record):
                return _Manifest("探针插件", ">=2.0.0,<3.0.0", "2.0")

        report = evaluate_upgrade(_Manager(), self.catalog, target_version="2.0.0")
        self.assertEqual(len(report.items), 1)
        self.assertEqual(report.items[0].category, IMPACT_UPDATE)


class _AppMixin:
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        import bandscope.ui.theme as theme

        theme.set_theme("light")
        app = QApplication.instance()
        if app is not None:
            from PyQt5.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()


class UpdatesSettingsPageTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.updates_instance = self.kernel.activate(
            _updates_plugin(), plugin_id="builtin.updates", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.service = self.kernel.service(CORE_UPDATES)
        self.store = self.updates_instance.context.settings_store()

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def _open_page(self):
        dialog = self.shell._open_settings_dialog("updates")
        self.app.processEvents()
        self.assertEqual(dialog.current_page_id, "builtin.updates:settings")
        page = dialog.page_widget("builtin.updates:settings")
        return dialog, page

    def test_shell_settings_dialog_hosts_updates_page(self):
        from bandscope.builtin.updates.settings_page import UpdatesSettingsPage

        dialog, page = self._open_page()
        self.assertIsInstance(page, UpdatesSettingsPage)
        self.assertEqual(page.source_combo.count(), 2)
        self.assertEqual(page.selected_source(), "github")
        self.assertTrue(page.account_group.isHidden())
        self.assertIn("当前版本：v", page.version_label.text())
        # 切到 MatElab：账号区显示
        page.source_combo.setCurrentIndex(page.source_combo.findData("matelab"))
        self.app.processEvents()
        self.assertFalse(page.account_group.isHidden())
        self.assertIn("MatElab", page.source_hint.text())
        dialog.close()
        self.app.processEvents()

    def test_save_cancel_clear_account_flow(self):
        dialog, page = self._open_page()
        # 选择 MatElab 并设置待保存账号（不弹模态框，直接注入面板草稿）
        page.source_combo.setCurrentIndex(page.source_combo.findData("matelab"))
        page._credentials = MatelabCredentials("alice", "secret")
        page._username = "alice"
        page._refresh_account()
        self.assertEqual(page.account_label.text(), "待保存账号：alice")
        page._request_save()
        self.app.processEvents()
        self.assertEqual(self.service.current_source(), "matelab")
        stored = self.service.stored_matelab_credentials()
        self.assertEqual((stored.username, stored.password), ("alice", "secret"))
        self.assertEqual(page.account_label.text(), "已保存账号：alice")
        self.assertIn("已保存", page.status_label.text())

        # 取消恢复最近保存的草稿
        page.source_combo.setCurrentIndex(page.source_combo.findData("github"))
        page._clear_account()
        page._cancel()
        self.assertEqual(page.selected_source(), "matelab")
        self.assertEqual(page._current_credentials(), stored)
        self.assertEqual(page.account_label.text(), "已保存账号：alice")
        self.assertEqual(self.service.current_source(), "matelab")

        # 清空账号并保存
        page._clear_account()
        page._request_save()
        self.app.processEvents()
        self.assertIsNone(self.service.stored_matelab_credentials())
        self.assertEqual(page.account_label.text(), "未设置账号")

        # 忙碌态禁用控件且忽略保存
        page._set_busy(True)
        self.assertFalse(page.source_combo.isEnabled())
        self.assertFalse(page.check_updates_button.isEnabled())
        self.assertFalse(page.buttons.button(QDialogButtonBox.Save).isEnabled())
        page.source_combo.setCurrentIndex(page.source_combo.findData("github"))
        page._request_save()
        self.assertEqual(self.service.current_source(), "matelab")
        page._set_busy(False)
        self.assertTrue(page.source_combo.isEnabled())
        page._discard_and_deactivate()
        self.assertFalse(page.is_active())
        page.shutdown()
        dialog.close()
        self.app.processEvents()

    def test_check_updates_runs_in_worker_and_reports_result(self):
        github = _FakeGithubClient(result=_check_result(update=False))
        self.service._github_client = github
        dialog, page = self._open_page()
        page._request_update_check()
        deadline = time.time() + 5.0
        while page.last_check_result is None and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.app.processEvents()
        self.assertIsNotNone(page.last_check_result, "后台检查更新未返回结果")
        self.assertTrue(page.last_check_result["ok"])
        self.assertFalse(page.last_check_result["update_available"])
        self.assertIn("已经是最新版本", page.status_label.text())
        self.assertEqual(github.calls, [(APP_VERSION, "CPU")])
        # 等待线程收尾并恢复忙碌态
        deadline = time.time() + 5.0
        while page.is_busy() and time.time() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertFalse(page.is_busy())
        page.shutdown()
        dialog.close()
        self.app.processEvents()

    def test_shell_default_admin_uses_core_updates_catalog_through_contract(self):
        from bandscope.builtin.updates.catalog import FetchedCatalog
        from bandscope.builtin.shell.plugin_manager import PluginManagerPage
        from tests.builtin.test_updates_support import (
            FakeCatalogClient,
            make_catalog_payload,
            make_entry,
            make_keys,
            signed_catalog_bytes,
        )

        key, keys = make_keys()
        payload = make_catalog_payload(
            [make_entry("probe.plugin", "1.0.0", name="探针插件")], revision=7
        )
        signature = signed_catalog_bytes(key, payload)
        fetched = FetchedCatalog(
            catalog=parse_catalog(payload),
            payload=payload,
            signature=signature,
            verified_at="2026-12-16T15:00:00+00:00",
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # 注入测试缓存目录/密钥/目录客户端，避免联网与真实密钥
        self.service._cache_dir = Path(tmp.name)
        self.service._trusted_keys = keys
        self.service._catalog_client_factory = lambda *_args: FakeCatalogClient(fetched)

        dialog = self.shell._open_settings_dialog("builtin.shell:plugins")
        self.app.processEvents()
        page = dialog.page_widget("builtin.shell:plugins")
        self.assertIsInstance(page, PluginManagerPage)
        # 构造时只读缓存（此时为空）
        self.assertIn("尚未获取官方目录", page.catalog_status.text())
        # 刷新 → 通过 core.updates 契约取回并验签缓存
        page._refresh_catalog(force=True)
        self.app.processEvents()
        self.assertEqual(page.catalog_table.rowCount(), 1)
        self.assertEqual(page.catalog_table.item(0, 0).text(), "探针插件")
        self.assertEqual(page.catalog_table.item(0, 1).text(), "1.0.0")
        self.assertIn("目录已更新", page.catalog_status.text())
        self.assertIn("2.0.0", page.catalog_status.text())
        self.assertIn("GitHub", page.catalog_status.text())
        # 之后断网：回退上次验证通过的缓存
        self.service._catalog_client_factory = lambda *_args: FakeCatalogClient(
            error=RuntimeError("网络不可用")
        )
        page._refresh_catalog(force=True)
        self.app.processEvents()
        self.assertEqual(page.catalog_table.rowCount(), 1)
        self.assertIn("离线", page.catalog_status.text())
        self.assertIn("缓存", page.catalog_status.text())
        self.assertIn("网络不可用", page.catalog_status.text())
        dialog.close()
        self.app.processEvents()


def _updates_plugin():
    from bandscope.builtin.updates.entry import UpdatesPlugin

    return UpdatesPlugin()


if __name__ == "__main__":
    unittest.main()
