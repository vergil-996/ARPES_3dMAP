# -*- coding: utf-8 -*-
"""MatElab 发布脚本的本地校验与记录结构：全部离线，不联网、不上传。"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bandscope.extensions import trust as trust_module
from bandscope.extensions.catalog import CATALOG_FILENAME
from bandscope.extensions.trust import (
    PURPOSE_CATALOG,
    PURPOSE_PLUGIN,
    build_signature,
    write_signature_sidecar,
)
from scripts.release import publish_matelab
from tests.support.plugins import test_signing_key

VERSION = "1.26.0"
PACKAGE_NAME = "BandScope-voxel_swarm_intro-1.6.0.bsplugin"
URL_ROOT = "https://github.com/vergil-996/ARPES_3dMAP/releases/download/v1.26.0"


class _FakeSession:
    """记录 API 调用的假会话；不联网。"""

    def __init__(self, *, items=None, dataset=None):
        self.calls = []
        self.items = list(items or [])
        self.dataset = list(dataset or [])

    def api(self, path, payload):
        self.calls.append((path, payload))
        if path == "eln_api/items":
            return {"code": 0, "items": self.items}
        if path == "eln_api/export":
            return {"code": 0, "dataset": self.dataset}
        return {"code": 0}


class PublishDryRunTests(unittest.TestCase):
    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.folder = Path(self._root.name)
        self.key_id, self.private_key, self.trusted = test_signing_key()
        patcher = mock.patch.object(trust_module, "TRUSTED_PLUGIN_KEYS", self.trusted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _build(self, *, host_version=VERSION, sign_catalog=True, sign_package=True):
        package = self.folder / PACKAGE_NAME
        payload = b"plugin-package-bytes"
        package.write_bytes(payload)
        entry = {
            "id": "voxel_swarm_intro",
            "name": "体素蜂群入场",
            "version": "1.6.0",
            "requires_app": ">=1.26.0,<2.0.0",
            "api_version": 5,
            "capabilities": ["volume_intro_overlay"],
            "notes": "",
            "package": {
                "name": PACKAGE_NAME,
                "url": f"{URL_ROOT}/{PACKAGE_NAME}",
                "size": len(payload),
                "sha256": hashlib.sha256(payload).hexdigest(),
            },
        }
        if sign_package:
            envelope = build_signature(
                self.private_key, payload, purpose=PURPOSE_PLUGIN, key_id=self.key_id
            )
            sidecar = write_signature_sidecar(package, envelope)
            entry["signature"] = {
                "name": sidecar.name,
                "url": f"{URL_ROOT}/{sidecar.name}",
                "size": sidecar.stat().st_size,
                "sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest(),
            }
        catalog_bytes = json.dumps(
            {
                "schema": 1,
                "revision": 1,
                "generated_at": "2026-12-10T00:00:00+00:00",
                "host": {"app_version": host_version, "api_versions": [5]},
                "plugins": [entry],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        catalog = self.folder / CATALOG_FILENAME
        catalog.write_bytes(catalog_bytes)
        if sign_catalog:
            write_signature_sidecar(
                catalog,
                build_signature(
                    self.private_key, catalog_bytes, purpose=PURPOSE_CATALOG, key_id=self.key_id
                ),
            )
        return catalog

    def _argv(self, catalog):
        return [
            "--version", VERSION,
            "--notebook", "BandScope发布测试",
            "--plugins-only",
            "--catalog", str(catalog),
            "--dry-run",
        ]

    def test_dry_run_validates_locally_without_touching_the_network(self):
        catalog = self._build()
        with mock.patch.object(publish_matelab, "MatelabSession") as session_cls:
            code = publish_matelab.main(self._argv(catalog))
        self.assertEqual(code, 0)
        session_cls.assert_not_called()

    def test_dry_run_rejects_a_catalog_for_another_host_version(self):
        catalog = self._build(host_version="1.25.1")
        with self.assertRaises(SystemExit) as ctx:
            publish_matelab.main(self._argv(catalog))
        self.assertIn("宿主版本", str(ctx.exception))

    def test_dry_run_rejects_an_unsigned_catalog(self):
        catalog = self._build(sign_catalog=False)
        with self.assertRaises(SystemExit):
            publish_matelab.main(self._argv(catalog))

    def test_dry_run_rejects_a_tampered_package(self):
        catalog = self._build()
        (self.folder / PACKAGE_NAME).write_bytes(b"tampered")
        with self.assertRaises(SystemExit):
            publish_matelab.main(self._argv(catalog))

    def test_dry_run_rejects_a_missing_package(self):
        catalog = self._build()
        (self.folder / PACKAGE_NAME).unlink()
        with self.assertRaises(SystemExit):
            publish_matelab.main(self._argv(catalog))

    def test_plugins_only_refuses_installers(self):
        catalog = self._build()
        with self.assertRaises(SystemExit):
            publish_matelab.main(
                self._argv(catalog) + ["--installer", f"CPU={self.folder / 'x.exe'}"]
            )

    def test_catalog_comes_from_the_catalog_path_not_the_plugin_dir(self):
        catalog = self._build()
        other = self.folder / "catalog-only"
        other.mkdir()
        moved = other / CATALOG_FILENAME
        moved.write_bytes(catalog.read_bytes())
        (other / f"{CATALOG_FILENAME}.sig").write_bytes(
            (self.folder / f"{CATALOG_FILENAME}.sig").read_bytes()
        )
        # 插件目录里留一份未签名的同名文件：脚本若取错目录就会失败。
        catalog.write_bytes(b"{}")
        (self.folder / f"{CATALOG_FILENAME}.sig").write_bytes(b"{}")

        argv = [
            "--version", VERSION,
            "--plugins-only",
            "--catalog", str(moved),
            "--plugin-dir", str(self.folder),
            "--dry-run",
        ]
        with mock.patch.object(publish_matelab, "MatelabSession") as session_cls:
            self.assertEqual(publish_matelab.main(argv), 0)
        session_cls.assert_not_called()

        with self.assertRaises(SystemExit):
            publish_matelab.main(argv[:4] + [str(catalog)] + argv[6:])

    def test_publish_without_installers_or_catalog_is_refused(self):
        with self.assertRaises(SystemExit):
            publish_matelab.main(["--version", VERSION, "--dry-run"])


class RecordShapeTests(unittest.TestCase):
    def _installer(self):
        return {
            "flavor": "CPU",
            "name": "bs-1.26.0-cpu-abcd",
            "filename": "BandScope-1.26.0-Windows-x64-CPU-Setup.exe",
            "size": 10,
            "hash": "a" * 64,
        }

    def _plugins(self):
        return [
            {"name": "p1", "filename": CATALOG_FILENAME, "size": 2, "hash": "b" * 64},
            {"name": "p2", "filename": PACKAGE_NAME, "size": 3, "hash": "c" * 64},
        ]

    def test_record_carries_manifest_installer_and_plugin_modules(self):
        session = _FakeSession()
        publish_matelab._create_release_record(
            session,
            "BandScope发布",
            VERSION,
            "说明",
            [self._installer()],
            plugin_uploads=self._plugins(),
        )
        update = next(payload for path, payload in session.calls if path == "eln_api/update")
        self.assertEqual(
            [module["name"] for module in update["addModule"]],
            ["manifest", "安装包", "插件"],
        )
        self.assertEqual(
            [add["module"] for add in update["add"]],
            ["安装包", "插件", "插件"],
        )

    def test_plugins_only_record_has_no_installer_module(self):
        session = _FakeSession()
        publish_matelab._create_release_record(
            session, "BandScope发布测试", VERSION, "", [], plugin_uploads=self._plugins()
        )
        update = next(payload for path, payload in session.calls if path == "eln_api/update")
        self.assertEqual([module["name"] for module in update["addModule"]], ["manifest", "插件"])

    def test_attach_plugins_appends_the_module_to_an_existing_record(self):
        session = _FakeSession(items=[{"sn": f"bandscope-release-{VERSION}"}], dataset=[])
        publish_matelab._attach_plugins(
            session, "BandScope发布", VERSION, self._plugins(), uid=f"bandscope-release-{VERSION}"
        )
        update = next(payload for path, payload in session.calls if path == "eln_api/update")
        self.assertEqual([module["name"] for module in update["addModule"]], ["插件"])
        self.assertEqual(len(update["add"]), 2)
        self.assertFalse(any(path == "eln_api/create" for path, _payload in session.calls))

    def test_attach_plugins_refuses_a_record_that_already_has_the_module(self):
        session = _FakeSession(
            items=[{"sn": f"bandscope-release-{VERSION}"}],
            dataset=[{"data": [{"name": "插件", "type": "files", "data": []}]}],
        )
        with self.assertRaises(SystemExit):
            publish_matelab._attach_plugins(
                session, "BandScope发布", VERSION, self._plugins(), uid=f"bandscope-release-{VERSION}"
            )
        self.assertFalse(any(path == "eln_api/update" for path, _payload in session.calls))

    def test_attach_plugins_requires_the_record_to_exist(self):
        session = _FakeSession(items=[{"sn": "bandscope-release-1.25.1"}])
        with self.assertRaises(SystemExit):
            publish_matelab._attach_plugins(
                session, "BandScope发布", VERSION, self._plugins(), uid=f"bandscope-release-{VERSION}"
            )


if __name__ == "__main__":
    unittest.main()
