# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import EXT_CANVAS_TEST_SURFACES
from bandscope.kernel import projects
from bandscope.kernel.registry import EventBus, ExtensionPointRegistry, ServiceRegistry
from bandscope.kernel.selftest_runner import (
    SelftestDriver,
    SelftestError,
    content_bound_passed,
    parse_numeric_selftest,
    run_selftest,
)
from tests.kernel._fixtures import write_plugin


def _selftest_payload(expected=None, *, timeout=5, schema=1):
    return {
        "schema": schema,
        "entry": "tests/selftest.py",
        "function": "run",
        "timeout": timeout,
        "tests": [
            {
                "name": "double",
                "inputs": {"x": [1, 2, 3]},
                "params": {"k": 2},
                "expected": {"y": list(expected or [2, 4, 6])},
            }
        ],
    }


def make_selftest_project(
    tmp: Path,
    *,
    expected=None,
    sleep=0.0,
    with_selftest=True,
    broken_entry=False,
) -> Path:
    selftest_json = json.dumps(_selftest_payload(expected), ensure_ascii=False)
    selftest_py = (
        "import time\n"
        "def run(inputs, params):\n"
        f"    time.sleep({float(sleep)})\n"
        "    return {'y': inputs['x'] * params.get('k', 1)}\n"
    )
    ui_selftest = (
        "def run(driver):\n"
        "    source = driver.load_synthetic_data('2d')\n"
        "    assert isinstance(source, str) and source\n"
        "    ws = driver.workspace()\n"
        "    assert 'views' in ws\n"
        "    assert driver.overlays('view-1') == []\n"
        "    driver.unload_plugin()\n"
    )
    extra = {}
    manifest_selftest = {}
    if with_selftest:
        extra["tests/selftest.json"] = selftest_json
        extra["tests/selftest.py"] = selftest_py
        extra["tests/ui_selftest.py"] = ui_selftest
        manifest_selftest = {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"}
    entry_source = (
        "def broken(:\n    pass\n"
        if broken_entry
        else "from bandscope.contracts.plugin import BandScopePlugin\n\n\nclass Plugin(BandScopePlugin):\n    def activate(self, ctx):\n        pass\n"
    )
    return write_plugin(
        tmp / "projects",
        "p.selftest",
        directory="selftest_plugin",
        version="1.0.0",
        selftest=manifest_selftest,
        entry_source=entry_source,
        extra_files=extra,
    )


class SelftestRunnerTests(unittest.TestCase):
    def test_numeric_and_interaction_selftest_pass_offscreen(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = make_selftest_project(Path(tmp))
            report = run_selftest(project, load_bundled=False, timeout=25)
            self.assertTrue(report.static_check_passed, report.details)
            self.assertTrue(report.numeric_passed, report.details)
            self.assertTrue(report.interaction_passed, report.details)
            self.assertTrue(report.passed, report.details)
            self.assertEqual(report.project_id, "p.selftest")
            self.assertEqual(report.content_sha256, projects.compute_tree_digest(project))
            self.assertEqual(report.details["numeric_state"], "passed")
            self.assertEqual(report.details["interaction_state"], "passed")
            self.assertIn("job_object_created", report.details)
            self.assertIsInstance(report.details["job_object_created"], bool)
            import os

            if os.name == "nt":
                self.assertTrue(report.details["job_object_created"])
                self.assertTrue(report.details["job_object_assigned"])
            cases = report.details["numeric_result"]["cases"]
            self.assertEqual(len(cases), 1)
            self.assertTrue(cases[0]["passed"])
            self.assertTrue(content_bound_passed(report, project))

    def test_numeric_mismatch_reports_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = make_selftest_project(Path(tmp), expected=[2, 4, 7])
            report = run_selftest(project, load_bundled=False, timeout=25)
            self.assertTrue(report.static_check_passed)
            self.assertFalse(report.numeric_passed)
            self.assertTrue(report.interaction_passed, report.details)
            self.assertFalse(report.passed)
            self.assertEqual(report.details["numeric_state"], "failed")
            cases = report.details["numeric_result"]["cases"]
            self.assertFalse(cases[0]["passed"])
            self.assertIn("不一致", cases[0]["error"])
            # 修改工程内容后，旧通过状态不再成立。
            (project / "entry.py").write_text(
                (project / "entry.py").read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8"
            )
            self.assertFalse(content_bound_passed(report, project))
            self.assertNotEqual(report.content_sha256, projects.compute_tree_digest(project))

    def test_numeric_timeout_is_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = make_selftest_project(Path(tmp), sleep=2.0, with_selftest=True)
            # 只保留数值自测声明，避免无必要的交互子进程。
            manifest_path = project / "plugin.json"
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            payload["selftest"] = {"numeric": "tests/selftest.json"}
            manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            selftest_json = project / "tests" / "selftest.json"
            spec = json.loads(selftest_json.read_text(encoding="utf-8"))
            spec["timeout"] = 1
            selftest_json.write_text(json.dumps(spec), encoding="utf-8")
            report = run_selftest(project, load_bundled=False, timeout=5)
            self.assertTrue(report.static_check_passed)
            self.assertFalse(report.numeric_passed)
            self.assertEqual(report.details["numeric_state"], "failed")
            self.assertTrue(report.details["numeric_result"]["timed_out"])

    def test_missing_declarations_report_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = make_selftest_project(Path(tmp), with_selftest=False)
            report = run_selftest(project, load_bundled=False, timeout=10)
            self.assertTrue(report.static_check_passed)
            self.assertFalse(report.numeric_passed)
            self.assertFalse(report.interaction_passed)
            self.assertFalse(report.passed)
            self.assertEqual(report.details["numeric_state"], "not_run")
            self.assertEqual(report.details["interaction_state"], "not_run")

    def test_static_failure_reports_false_without_spawning(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = make_selftest_project(Path(tmp), broken_entry=True)
            report = run_selftest(project, load_bundled=False, timeout=10)
            self.assertFalse(report.static_check_passed)
            self.assertFalse(report.passed)
            self.assertTrue(report.details["static_problems"])

    def test_parse_numeric_selftest_validation(self):
        spec, problems = parse_numeric_selftest(_selftest_payload())
        self.assertEqual(problems, [])
        self.assertEqual(spec["schema"], 1)
        self.assertEqual(spec["entry"], "tests/selftest.py")
        self.assertEqual(len(spec["tests"]), 1)
        for bad in (
            {"schema": 2, "tests": []},
            {"schema": 1, "timeout": 99, "tests": []},
            {"schema": 1, "tests": []},
            {"schema": 1, "tests": [{"name": "a", "inputs": {}, "params": {}, "expected": {}}]},
        ):
            _spec, bad_problems = parse_numeric_selftest(bad)
            self.assertTrue(bad_problems, msg=bad)

    def test_driver_uses_canvas_test_surfaces_extension_point_only(self):
        class _FakeSurface:
            def __init__(self, kind):
                self.kind = kind
                self.closed = False

            def close(self):
                self.closed = True

        class _Provider:
            surface_kind = "3d"

            def __init__(self):
                self.created = []

            def create(self, *, view_id="selftest-view"):
                surface = _FakeSurface("3d")
                self.created.append((view_id, surface))
                return surface

        extensions = ExtensionPointRegistry()
        services = ServiceRegistry()
        runtime = SimpleNamespace(
            extensions=extensions,
            services=services,
            events=EventBus(),
            active_instance=lambda plugin_id: None,
        )
        provider = _Provider()
        extensions.add(
            EXT_CANVAS_TEST_SURFACES,
            provider,
            owner_plugin_id="builtin.canvas",
            owner_token="token-canvas",
        )
        driver = SelftestDriver(runtime, plugin_id="p.driver")
        surface = driver._surface("3d", "view-1")
        self.assertEqual(surface.kind, "3d")
        self.assertIs(driver._surface("3d", "view-1"), surface)
        self.assertEqual(provider.created[0][0], "view-1")
        with self.assertRaises(SelftestError) as ctx:
            driver._surface("2d", "view-1")
        self.assertEqual(ctx.exception.code, ErrorCode.SURFACE_UNAVAILABLE)
        self.assertEqual(driver.overlays("view-1"), [])
        driver.close()
        self.assertTrue(surface.closed)
        self.assertEqual(driver.overlays("view-1"), [])


if __name__ == "__main__":
    unittest.main()
