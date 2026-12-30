# -*- coding: utf-8 -*-
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

from bandscope.contracts.errors import ErrorCode
from bandscope.kernel import packaging, trust
from tests.kernel._fixtures import write_legacy_plugin, write_plugin


class ScopePackageTests(unittest.TestCase):
    def test_rebuilding_unmarked_actions_does_not_silently_opt_in(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        project = make_project(root)
        path = project / "plugin.json"
        source = json.loads(path.read_text(encoding="utf-8"))
        source["contributes"] = {"agent_tools": ["p.pack:calc"]}
        path.write_text(json.dumps(source), encoding="utf-8")
        original = path.read_bytes()
        built = packaging.build_package(project, root / "out")
        verified = packaging.verify_archive(built.path)
        self.assertEqual(verified.manifest.action_access_version, 1)
        self.assertEqual(verified.manifest.action_access, {})
        self.assertEqual(verified.manifest.contributes.agent_tools, ("p.pack:calc",))
        self.assertEqual(path.read_bytes(), original)
        with self.assertRaises(packaging.PackagingError):
            packaging.verify_archive(built.path, app_version="2.2.2")
        legacy = packaging.build_package(project, root / "older", app_version="2.2.2")
        self.assertEqual(packaging.verify_archive(legacy.path).manifest.action_access_version, 0)


def make_project(tmp: Path, plugin_id: str = "p.pack") -> Path:
    return write_plugin(
        tmp / "projects",
        plugin_id,
        directory=plugin_id.replace(".", "_"),
        version="1.2.3",
        provides=["svc.demo"],
        selftest={"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
        extra_files={
            "README.md": "# demo\n",
            "notes.txt": "hello world\n",
            "style.qss": "QWidget { color: black; }\n",
            "assets/icon.svg": "<svg xmlns='http://www.w3.org/2000/svg'/>",
            "tests/selftest.json": '{"schema": 1, "tests": []}',
            "tests/ui_selftest.py": "def run(driver):\n    pass\n",
            "tests/extra_test.py": "raise RuntimeError('must not be packaged')\n",
            "data.csv": "a,b\n1,2\n",
            "data.npz": b"not packaged",
            "secrets.key": "TOP SECRET",
            ".env": "TOKEN=secret",
            ".hidden/secret.py": "print('hidden')\n",
            "__pycache__/entry.cpython-312.pyc": b"bytecode",
        },
    )


class PackagingTests(unittest.TestCase):
    def test_repeated_builds_are_byte_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base)
            first = packaging.build_package(project, base / "out1")
            time.sleep(0.01)
            # 修改源文件 mtime 不应改变产物摘要。
            os.utime(project / "entry.py", (1_000_000, 1_000_000))
            second = packaging.build_package(project, base / "out2")
            self.assertEqual(first.package_sha256, second.package_sha256)
            self.assertEqual(first.path.read_bytes(), second.path.read_bytes())
            self.assertEqual(first.content_digest, second.content_digest)
            self.assertEqual(first.plugin_id, "p.pack")
            self.assertEqual(first.version, "1.2.3")
            self.assertTrue(first.path.name.endswith(".bsplugin"))
            with zipfile.ZipFile(first.path) as archive:
                infos = archive.infolist()
                names = [info.filename for info in infos]
                self.assertEqual(names, sorted(names, key=packaging.archive_entry_sort_key))
                for info in infos:
                    self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                    self.assertEqual(info.create_system, 3)
                    self.assertEqual((info.external_attr >> 16) & 0o777, 0o644)

    def test_whitelist_includes_selftest_files_and_excludes_private_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base)
            result = packaging.build_package(project, base / "out")
            files = set(result.files)
            expected_present = {
                "plugin.json",
                "entry.py",
                "README.md",
                "notes.txt",
                "style.qss",
                "assets/icon.svg",
                "tests/selftest.json",
                "tests/ui_selftest.py",
            }
            self.assertTrue(expected_present <= files, msg=sorted(expected_present - files))
            for forbidden in (
                "tests/extra_test.py",
                "data.csv",
                "data.npz",
                "secrets.key",
                ".env",
                ".hidden/secret.py",
                "__pycache__/entry.cpython-312.pyc",
            ):
                self.assertNotIn(forbidden, files)
            verified = packaging.verify_archive(result.path, app_version="2.0.0")
            self.assertEqual(verified.manifest.id, "p.pack")
            self.assertEqual(verified.package_sha256, result.package_sha256)
            self.assertEqual(verified.manifest.selftest.numeric, "tests/selftest.json")
            self.assertIn("tests/ui_selftest.py", verified.files)
            inspected = packaging.inspect_package(result.path)
            self.assertEqual(inspected.id, "p.pack")

    def test_verify_archive_detects_content_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base)
            result = packaging.build_package(project, base / "out")
            with self.assertRaises(packaging.PackagingError) as ctx:
                packaging.verify_archive(result.path, expected_files={"plugin.json": b"{}"})
            self.assertEqual(ctx.exception.code, ErrorCode.MANIFEST_INVALID)

    def test_legacy_project_and_legacy_archive_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            legacy_dir = write_legacy_plugin(base / "projects", "legacy_plugin", api_version=3)
            with self.assertRaises(packaging.PackagingError) as ctx:
                packaging.build_package(legacy_dir, base / "out")
            self.assertEqual(ctx.exception.code, ErrorCode.LEGACY_API_UNSUPPORTED)

            archive_path = base / "legacy.bsplugin"
            with zipfile.ZipFile(archive_path, "w") as archive:
                legacy_manifest = json.loads((legacy_dir / "plugin.json").read_text(encoding="utf-8"))
                archive.writestr("plugin.json", json.dumps(legacy_manifest))
                archive.writestr("plugin.py", "# legacy\n")
            with self.assertRaises(packaging.PackagingError) as ctx2:
                packaging.inspect_package(archive_path, app_version="2.0.0")
            self.assertEqual(ctx2.exception.code, ErrorCode.LEGACY_API_UNSUPPORTED)

    def test_external_reserved_plugin_id_rejected_during_packaging(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = write_plugin(base / "projects", "builtin.hijack")
            with self.assertRaises(packaging.PackagingError) as ctx:
                packaging.build_package(project, base / "out")
            self.assertEqual(ctx.exception.code, ErrorCode.RESERVED_PLUGIN_ID)

    def test_archive_path_traversal_and_bytecode_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base)
            good = packaging.build_package(project, base / "out")
            with zipfile.ZipFile(good.path) as archive:
                contents = {info.filename: archive.read(info) for info in archive.infolist()}
            for bad_name in ("../escape.py", "/absolute.py", "a/../../b.py", "__pycache__/x.pyc", "tests/a.pyc"):
                bad_path = base / ("bad_" + str(abs(hash(bad_name))) + ".bsplugin")
                with zipfile.ZipFile(bad_path, "w") as archive:
                    for name, data in contents.items():
                        archive.writestr(name, data)
                    archive.writestr(bad_name, b"bad")
                with self.assertRaises(packaging.PackagingError, msg=bad_name) as ctx:
                    packaging.verify_archive(bad_path, app_version="2.0.0")
                self.assertEqual(ctx.exception.code, ErrorCode.MANIFEST_INVALID, msg=bad_name)

    def test_extract_archive_is_safe_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base)
            built = packaging.build_package(project, base / "out")
            destination = base / "extracted"
            verified = packaging.extract_archive(built.path, destination, app_version="2.0.0")
            self.assertEqual(verified.manifest.id, "p.pack")
            self.assertTrue((destination / "plugin.json").is_file())
            self.assertTrue((destination / "tests" / "ui_selftest.py").is_file())
            self.assertFalse((destination / "tests" / "extra_test.py").exists())
            with self.assertRaises(packaging.PackagingError) as ctx:
                packaging.extract_archive(built.path, destination, app_version="2.0.0")
            self.assertEqual(ctx.exception.code, ErrorCode.FILE_EXISTS)


class TrustTests(unittest.TestCase):
    def _keypair(self):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        private = Ed25519PrivateKey.generate()
        public_b64 = trust.encode_public_key(private.public_key())
        return private, {  # type: ignore[return-value]
            "ephemeral-test": public_b64,
        }

    def test_ed25519_sign_and_verify_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base, "p.signed")
            built = packaging.build_package(project, base / "out")
            private, trusted = self._keypair()
            data = built.path.read_bytes()
            envelope = trust.build_signature(private, data, purpose=trust.PURPOSE_PLUGIN, key_id="ephemeral-test")
            sidecar = trust.write_signature_sidecar(built.path, envelope)
            self.assertTrue(sidecar.is_file())
            self.assertEqual(
                trust.verify_file(built.path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted),
                "ephemeral-test",
            )
            source = trust.inspect_package_source(built.path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
            self.assertEqual(source.kind, trust.SOURCE_OFFICIAL)
            self.assertTrue(source.verified)
            self.assertFalse(source.rejected)
            self.assertIn("官方已验证", trust.describe_source({"kind": "official", "verified": True, "key_id": "ephemeral-test"}))

    def test_tampered_package_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = make_project(base, "p.tampered")
            built = packaging.build_package(project, base / "out")
            private, trusted = self._keypair()
            data = built.path.read_bytes()
            envelope = trust.build_signature(private, data, purpose=trust.PURPOSE_PLUGIN, key_id="ephemeral-test")
            trust.write_signature_sidecar(built.path, envelope)
            built.path.write_bytes(data + b"\x00")
            with self.assertRaises(trust.TrustError) as ctx:
                trust.verify_file(built.path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
            self.assertEqual(ctx.exception.code, ErrorCode.SIGNATURE_INVALID)
            source = trust.inspect_package_source(built.path, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)
            self.assertEqual(source.kind, trust.SOURCE_INVALID)
            self.assertTrue(source.rejected)
            self.assertIn("签名", source.reason)

    def test_wrong_purpose_unknown_key_and_tampered_signature_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "sample.bsplugin"
            target.write_bytes(b"hello package bytes")
            private, trusted = self._keypair()
            envelope = trust.build_signature(private, target.read_bytes(), purpose=trust.PURPOSE_PLUGIN, key_id="ephemeral-test")
            trust.write_signature_sidecar(target, envelope)
            with self.assertRaises(trust.TrustError):
                trust.verify_file(target, purpose=trust.PURPOSE_CATALOG, trusted_keys=trusted)
            with self.assertRaises(trust.TrustError):
                trust.verify_file(target, purpose=trust.PURPOSE_PLUGIN, trusted_keys={})
            bad_envelope = trust.SignatureEnvelope(
                protocol=envelope.protocol,
                key_id=envelope.key_id,
                algorithm=envelope.algorithm,
                signature=bytes([envelope.signature[0] ^ 0xFF]) + envelope.signature[1:],
            )
            with self.assertRaises(trust.TrustError):
                trust.verify_signature(target.read_bytes(), bad_envelope, purpose=trust.PURPOSE_PLUGIN, trusted_keys=trusted)

    def test_parse_signature_rejects_malformed(self):
        cases = [
            b"not json",
            b"[]",
            b'{"protocol": 2, "algorithm": "ed25519", "key_id": "k", "signature": "AAAA"}',
            b'{"protocol": 1, "algorithm": "rsa", "key_id": "k", "signature": "AAAA"}',
            b'{"protocol": 1, "algorithm": "ed25519", "signature": "AAAA"}',
            b'{"protocol": 1, "algorithm": "ed25519", "key_id": "k"}',
            b'{"protocol": 1, "algorithm": "ed25519", "key_id": "k", "signature": "***"}',
        ]
        for raw in cases:
            with self.assertRaises(trust.TrustError, msg=raw):
                trust.parse_signature(raw)

    def test_missing_signature_is_local_unsigned_not_official(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "unsigned.bsplugin"
            target.write_bytes(b"package")
            source = trust.inspect_package_source(target)
            self.assertEqual(source.kind, trust.SOURCE_LOCAL)
            self.assertFalse(source.verified)
            self.assertFalse(source.rejected)
            self.assertEqual(trust.describe_source({"kind": "local"}), "本地未验证")

    def test_builtin_trusted_key_is_configured(self):
        self.assertIn("bandscope-official-2026", trust.TRUSTED_PLUGIN_KEYS)
        self.assertTrue(trust.TRUSTED_PLUGIN_KEYS["bandscope-official-2026"])


if __name__ == "__main__":
    unittest.main()
