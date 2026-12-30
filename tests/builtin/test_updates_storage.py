"""更新下载、安装成功回执与启动后核对，使用隔离的双构型合成文件。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bandscope.app_metadata import installer_asset_name
from bandscope.builtin.updates import downloads, net, update_service
from bandscope.builtin.updates.service import UpdateService
from bandscope.builtin.updates.sources import SOURCE_GITHUB, SOURCE_MATELAB
from bandscope.kernel.storage_paths import StoragePaths


def digest(content):
    return hashlib.sha256(content).hexdigest()


class StorageDownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "测试 100%"
        self.storage = StoragePaths(self.root / "data", self.root / "cache")
        self.ctx = SimpleNamespace(get_service=self.get_service)
        self.updates = self.storage.cache / "updates"
        self.receipts = Path(self.storage.path("receipts"))
        self.receipts.mkdir(parents=True)
        self.version = "2.4.0"
        self.content = b"synthetic setup"

    def get_service(self, name, *, required):
        self.assertEqual(name, "kernel.storage_paths")
        self.assertFalse(required)
        return self.storage

    def client(self, flavor="CPU"):
        service = UpdateService(self.ctx, app_version=self.version, flavor=flavor,
                                opener=lambda *a, **kw: io.BytesIO(self.content))
        self.addCleanup(service.shutdown)
        return service

    def download(self, service, *, directory=None, launch=True):
        name = installer_asset_name(self.version, service.flavor)
        asset = update_service.ReleaseAsset(name, f"https://github.com/test/{name}",
                                             len(self.content), digest(self.content))
        result = service.download_installer(asset, destination_dir=directory)
        self.assertTrue(result["ok"], result)
        path = Path(result["path"])
        with patch.object(update_service, "_powershell_authenticode", return_value=("Valid", "")):
            self.assertTrue(service.verify_installer(path, result["sha256"])["ok"])
        if launch:
            with patch.object(update_service.subprocess, "Popen") as popen, patch.object(sys, "platform", "win32"):
                self.assertTrue(service.launch_installer(path)["ok"])
                args = popen.call_args.args[0]
                if directory:
                    self.assertFalse(any(arg.startswith("/BandScopeUpdate=") for arg in args))
                else:
                    self.assertIn("/BandScopeUpdate=" + path.parent.name, args)
        return path

    def exe(self, flavor="CPU"):
        name = "BandScope.exe" if flavor == "CPU" else "BandScope_NVIDIA.exe"
        path = self.root / "应用" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"synthetic app")
        return path

    def receipt(self, path, exe, **changes):
        fields = dict(id=path.parent.name, version=self.version, directory=str(exe.parent),
                      executable=exe.name, flavor="NVIDIA" if "NVIDIA" in exe.name else "CPU",
                      source=str(path), sha256=digest(self.content),
                      executable_sha256=digest(exe.read_bytes()))
        fields.update(changes)
        receipt = self.receipts / (path.parent.name + ".ini")
        text = "[installed]\n" + "".join(f"{key}={value}\n" for key, value in fields.items())
        receipt.write_text(text, encoding="utf-8-sig")
        return receipt

    def finish(self, exe, flavor="CPU"):
        return downloads.finish_installers((self.updates,), self.receipts, exe, self.version, flavor)

    def test_network_completion_conflict_cancellation_and_retries_preserve_other_files(self):
        target = self.root / "file"
        partial = self.root / "file.part"
        partial.write_bytes(b"not ours")
        with self.assertRaises(net.NetworkError):
            net.save_stream(io.BytesIO(b"blob"), target, cancelled=lambda: True)
        self.assertFalse(target.exists())
        with self.assertRaises(FileExistsError):
            net.save_stream(io.BytesIO(b"blob"), target, progress=lambda *_: target.write_bytes(b"another"))
        self.assertEqual(target.read_bytes(), b"another")
        with self.assertRaises(FileExistsError):
            net.save_stream(io.BytesIO(b"retry"), target)
        self.assertEqual(partial.read_bytes(), b"not ours")
        self.assertEqual(list(self.root.glob("*.part")), [partial])

    def test_explicit_target_never_enrolled_or_overwritten(self):
        service = self.client()
        folder = self.root / "export"
        path = self.download(service, directory=folder)
        self.assertEqual(list(folder.iterdir()), [path])
        path.write_bytes(b"edited")
        asset = update_service.ReleaseAsset(path.name, "https://github.com/a", 1, digest(b"1"))
        self.assertFalse(service.download_installer(asset, destination_dir=folder)["ok"])
        self.assertEqual(path.read_bytes(), b"edited")
        self.assertFalse(self.updates.exists())

    def test_switch_source_and_cancel_preserve_legacy_and_incomplete_files(self):
        service = self.client()
        self.updates.mkdir(parents=True)
        legacy = self.updates / installer_asset_name("2.2.2", "CPU")
        other = self.updates / "busy.part"
        legacy.write_bytes(b"legacy package")
        other.write_bytes(b"active")
        service.set_source(SOURCE_MATELAB)
        service.set_source(SOURCE_GITHUB)
        name = installer_asset_name(self.version, service.flavor)
        asset = update_service.ReleaseAsset(name, f"https://github.com/test/{name}",
                                             len(self.content), digest(self.content))

        def cancel(*_):
            raise update_service.UpdateError("取消本次下载")

        self.assertFalse(service.download_installer(asset, progress=cancel)["ok"])
        self.assertEqual(set(self.updates.iterdir()), {legacy, other})
        self.download(service)
        self.finish(self.exe())
        self.assertEqual(legacy.read_bytes(), b"legacy package")
        self.assertEqual(other.read_bytes(), b"active")

    def test_failed_verification_does_not_enroll_a_launch(self):
        service = self.client()
        path = self.download(service, launch=False)
        self.assertFalse(service.verify_installer(path, "0" * 64)["ok"])
        with patch.object(update_service.subprocess, "Popen") as popen:
            self.assertFalse(service.launch_installer(path)["ok"])
            popen.assert_not_called()
        self.assertEqual(json.loads((path.parent / "download.json").read_text())["state"], "downloaded")

    def test_cpu_nvidia_receipts_remove_only_confirmed_download_once(self):
        for flavor in ("CPU", "NVIDIA"):
            with self.subTest(flavor=flavor):
                service = self.client(flavor)
                path = self.download(service)
                cancelled = self.download(service, launch=False)
                self.assertNotEqual(cancelled.parent, path.parent)
                self.assertEqual(path.parent.parent, self.updates)
                other = path.parent / "other.txt"
                other.write_bytes(b"preserve")
                exe = self.exe(flavor)
                self.assertTrue(self.finish(exe, flavor))
                self.assertTrue(path.exists())
                self.receipt(cancelled, exe)
                receipt = self.receipt(path, exe)
                for _ in range(2):
                    self.finish(exe, flavor)
                    self.assertFalse(path.exists())
                    self.assertTrue(cancelled.is_file())
                    self.assertEqual(other.read_bytes(), b"preserve")
                    self.assertTrue(receipt.is_file())

    def test_mismatches_in_any_receipt_field_do_not_authorize_cleanup(self):
        path = self.download(self.client())
        exe = self.exe()
        for key in ("id", "version", "directory", "executable", "flavor", "source", "sha256",
                    "executable_sha256"):
            with self.subTest(key=key):
                self.receipt(path, exe, **{key: "unrelated"})
                self.finish(exe)
                self.assertTrue(path.is_file())
        self.receipt(path, exe)
        self.finish(self.exe("NVIDIA"), "NVIDIA")
        self.assertTrue(path.exists())
        with patch.object(Path, "unlink", side_effect=PermissionError("locked")):
            self.assertTrue(self.finish(exe))
        self.assertTrue(path.exists())
        self.finish(exe)
        self.assertFalse(path.exists())

    def test_hardlinked_download_metadata_or_installer_never_authorizes_removal(self):
        path = self.download(self.client())
        exe = self.exe()
        receipt = self.receipt(path, exe)
        alias = self.root / "outside"
        for target in (receipt, path.parent / "download.json", path):
            with self.subTest(target=target.name):
                alias.hardlink_to(target)
                self.finish(exe)
                self.assertTrue(path.is_file())
                self.assertTrue(alias.is_file())
                alias.unlink()

    def test_changed_replaced_and_relocated_files_are_never_deleted(self):
        service = self.client()
        exe = self.exe()
        for kind in ("digest", "file", "directory", "marker"):
            with self.subTest(kind=kind):
                path = self.download(service)
                self.receipt(path, exe)
                info = path.stat()
                if kind == "digest":
                    path.write_bytes(b"X" * len(self.content))
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                elif kind == "file":
                    path.rename(path.with_suffix(".previous"))
                    path.write_bytes(self.content)
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                elif kind == "directory":
                    prior = path.parent.rename(path.parent.with_suffix(".previous"))
                    path.parent.mkdir()
                    for file in prior.iterdir():
                        file.rename(path.parent / file.name)
                else:
                    marker = path.parent / "download.json"
                    record = json.loads(marker.read_text())
                    record["files"][0]["name"] = "../other.exe"
                    marker.write_text(json.dumps(record))
                self.finish(exe)
                self.assertTrue(path.exists())

    def test_storage_ready_gates_cleanup_and_includes_previous_cache(self):
        path = self.download(self.client())
        exe = self.exe()
        self.receipt(path, exe)
        old = self.storage.cache
        self.storage = StoragePaths(self.storage.data, self.root / "new-cache")
        self.storage.previous_caches = lambda: (str(old),)
        service = self.client()
        service._storage_ready({})
        self.assertIsNone(service._cleanup_thread)
        self.assertTrue(path.is_file())
        with patch.object(sys, "frozen", True, create=True), patch.object(sys, "executable", str(exe)):
            service._storage_ready({})
            service._cleanup_thread.join(timeout=2)
        self.assertFalse(path.exists())

    def test_unavailable_storage_never_falls_back_to_appdata(self):
        service = self.client()
        asset = update_service.ReleaseAsset(installer_asset_name(self.version, "CPU"),
                                             "https://github.com/x", 1, digest(b"x"))
        with patch.object(self.storage, "path", side_effect=OSError("offline")), \
                patch.object(update_service, "update_cache_dir", side_effect=AssertionError):
            self.assertFalse(service.download_installer(asset)["ok"])

    def test_installer_declares_same_receipt_fields_and_excludes_data(self):
        script = Path(__file__).resolve().parents[2] / "packaging/windows/BandScope.iss"
        source = script.read_text(encoding="utf-8")
        for text in ("CurStep = ssDone", "{param:BandScopeUpdate|}", "{srcexe}", "{app}",
                     "installation-receipts", "executable_sha256=", "sha256=", "UsePreviousAppDir=yes",
                     r"\UserData\*", r"\Cache\*", r"\.bandscope-*\*"):
            self.assertIn(text, source)
        self.assertNotIn("[UninstallDelete]", source)
