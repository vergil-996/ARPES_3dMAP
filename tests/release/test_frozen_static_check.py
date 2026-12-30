"""The frozen audit must also produce usable diagnostics for incomplete builds."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from scripts.validation.qa_wave6.qa6 import frozen_static_check


class FrozenAuditTests(unittest.TestCase):
    def test_offline_translation_files_must_be_complete_and_match_source(self):
        with TemporaryDirectory() as folder:
            source, bundle = Path(folder) / "source", Path(folder) / "dist"
            for path in (source, bundle):
                path.mkdir()
                for code in ("zh", "en", "de"):
                    (path / f"{code}.json").write_text(json.dumps({"label": code}), encoding="utf8")
            self.assertEqual(frozen_static_check.translation_issues(bundle, source), [])
            for value in (None, "{}", "{", '{"label": ""}', '{"label":"en"}', '{"wrong":"de"}'):
                with self.subTest(value=value):
                    file = bundle / "de.json"
                    if value is None:
                        file.unlink()
                    else:
                        file.write_text(value, encoding="utf8")
                    errors = frozen_static_check.translation_issues(bundle, source)
                    self.assertTrue(any(err.startswith("de.json:") for err in errors))

    def test_user_trees_and_staging_block_both_flavors_without_logging_contents(self):
        for flavor in ("cpu", "nvidia"):
            for name in ("UserData", "cAcHe", ".bandscope-migrate-abc", "_internal/UserData"):
                with self.subTest(flavor=flavor, name=name), TemporaryDirectory() as folder:
                    base = Path(folder)
                    dist = base / "dist"
                    tree = dist / name
                    tree.mkdir(parents=True)
                    if name != "cAcHe":
                        (tree / "private-session.json").write_text("do not ship")
                    report = base / "audit.json"
                    with redirect_stdout(io.StringIO()):
                        status = frozen_static_check.main([
                            "--dist-dir", str(dist), "--flavor", flavor, "--json-out", str(report),
                        ])
                    self.assertEqual(status, 1)
                    raw = report.read_text(encoding="utf8")
                    self.assertNotIn("private-session.json", raw)
                    checks = json.loads(raw)["checks"]
                    self.assertEqual(checks[0]["detail"], [name])
                    self.assertFalse(checks[0]["passed"])

    def test_bad_bundle_reports_paths_against_the_distribution_root(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            dist = base / "cupy-builds" / "BandScope"
            internal = dist / "_internal"
            builtin = internal / "bandscope" / "builtin"
            builtin.mkdir(parents=True)
            manifest = {"bundled_plugins": [
                {"id": "builtin.stub", "directory": "stub", "status": "implemented"}
            ]}
            (builtin / "product_manifest.json").write_text(json.dumps(manifest), encoding="utf8")
            report = base / "audit.json"

            def audit():
                with redirect_stdout(io.StringIO()):
                    status = frozen_static_check.main([
                        "--dist-dir", str(dist), "--flavor", "cpu", "--json-out", str(report),
                    ])
                self.assertEqual(status, 1)
                data = json.loads(report.read_text(encoding="utf8"))
                self.assertEqual(Path(data["dist_dir"]), dist.resolve())
                checks = {row["name"]: row["passed"] for row in data["checks"]}
                return (checks["启动平台信息采用 Windows 本机回退"],
                        next(value for name, value in checks.items() if name.startswith("CPU package")))

            self.assertEqual(audit(), (True, True))
            (internal / "_wmi.cp313-win_amd64.pyd").write_bytes(b"stub")
            (internal / "cupy").mkdir()
            self.assertEqual(audit(), (False, False))

    def test_nvidia_directory_alone_cannot_prove_cupy_has_a_backend(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            dist = base / "BandScope_NVIDIA"
            internal = dist / "_internal"
            (internal / "cupy").mkdir(parents=True)
            (internal / "nvidia").mkdir()
            report = base / "audit.json"

            def cuda_checks():
                with redirect_stdout(io.StringIO()):
                    frozen_static_check.main(["--dist-dir", str(dist), "--flavor", "nvidia",
                                              "--json-out", str(report)])
                checks = json.loads(report.read_text(encoding="utf8"))["checks"]
                return tuple(next(c["passed"] for c in checks if c["name"].startswith(name))
                             for name in ("CuPy compiled", "NVIDIA package includes", "CUDA wheel DLLs",
                                          "NVRTC has adjacent"))

            self.assertEqual(cuda_checks(), (False, False, True, False))
            backend = internal / "cupy_backends" / "cuda"
            backend.mkdir(parents=True)
            (backend / "_softlink.cp312-win_amd64.pyd").write_bytes(b"stub")
            self.assertEqual(cuda_checks(), (True, False, True, False))
            nvrtc = Path("nvidia/cu13/bin/x86_64/nvrtc64_130_0.dll")
            bundled = internal / "Lib" / "site-packages" / nvrtc
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"stub")
            self.assertEqual(cuda_checks(), (True, True, True, False))
            (bundled.parent / "nvrtc-builtins64_133.dll").write_bytes(b"stub")
            self.assertEqual(cuda_checks(), (True, True, True, True))
            extra = internal / nvrtc
            extra.parent.mkdir(parents=True)
            extra.write_bytes(b"stub")
            self.assertEqual(cuda_checks(), (True, True, False, True))
