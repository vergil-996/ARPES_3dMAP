"""插件制作的可复验基线。只使用临时制作工程与内核的离屏自测。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bandscope.builtin.agent.auth import AuthorizationManager
from bandscope.builtin.agent.projects import ProjectService, TrialHost
from bandscope.contracts.agent import SelfTestReport
from bandscope.kernel import packaging, projects, selftest_runner
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.trial import TrialManager


def _manifest(pid, version, entry="entry:Plugin"):
    return json.dumps({
        "manifest_version": 2, "id": pid, "name": "试用样例", "version": version,
        "api_version": "2.0", "requires_app": ">=2.0.0,<3.0.0", "entry_point": entry,
    })


class TrialRecoveryTests(unittest.TestCase):
    pid = "lab_recovery"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=root)
        self.addCleanup(self.kernel.shutdown)
        self.kernel.configure_policy({})
        self.manager = TrialManager(self.kernel, trial_root=root / "trials")
        self.addCleanup(self.manager.end_all)
        self.service = ProjectService(
            root / "plugin-data" / "builtin.agent",
            authorization=AuthorizationManager("ask"), trial_host=TrialHost(self.manager),
        )

    def _write_version(self, number, *, broken=False):
        pid = self.pid
        baseline = self.service.store.digest(pid) if self.service.exists(pid) else ""
        receipt = self.service.write_file(pid, "plugin.json", _manifest(pid, f"0.{number}.0"), baseline)
        self.assertTrue(receipt["ok"], receipt)
        activation = "raise RuntimeError('activation failed')" if broken else "pass"
        code = (
            "from bandscope.contracts.plugin import BandScopePlugin\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx):\n"
            f"        {activation}\n"
            "    def evaluate(self):\n"
            f"        return {number}\n"
        )
        written = self.service.write_file(pid, "entry.py", code, receipt["project_digest"])
        self.assertTrue(written["ok"], written)
        return written["project_digest"]

    def _three_versions(self, *, via_agent):
        pid = self.pid
        version_digests = {}
        for n in (1, 2, 3):
            digest = self._write_version(n, broken=n == 3)
            version_digests[n] = digest
            if via_agent:
                invoke = self.service.load_project if n == 1 else self.service.reload_project
                result = invoke(pid, confirm_callback=lambda prompt: prompt["content_sha256"] == digest)
            elif n == 1:
                result = self.manager.load(
                    self.service.project_dir(pid), confirmed_content_sha256=digest
                ).to_dict()
            else:
                result = self.manager.reload(pid, confirmed_content_sha256=digest).to_dict()
            self.assertEqual(result["ok"], n != 3, result)
            if n == 3:
                self.assertEqual(result["code"], "reload_rolled_back", result)
            expected = min(n, 2)
            active = self.kernel.active_instance(pid)
            self.assertIsNotNone(active)
            status = self.manager.status(pid)
            self.assertEqual(
                (active.version, active.plugin.evaluate(), status.version, result["status"]["version"]),
                (f"0.{expected}.0", expected, f"0.{expected}.0", f"0.{expected}.0"),
            )
            self.assertTrue(status.active)
            self.assertEqual(status.content_sha256, version_digests[expected])
            self.assertEqual(result["status"]["content_sha256"], status.content_sha256)
            if via_agent:
                self.assertEqual(result["content_sha256"], status.content_sha256)
                self.assertEqual(result["banner"]["version"], status.version)
                if n == 3:
                    self.assertTrue(result["restored_previous"])
                    self.assertTrue(result["banner"]["rolled_back"])
                    self.assertTrue(self.service.auth.gate_for(pid).loaded)
        self.assertTrue(status.rollback_available)
        self.assertEqual(self.service.check(pid)["version"], "0.3.0")
        self.assertEqual(self.service.store.digest(pid), version_digests[3])
        repair = self.service.write_file(pid, "README.md", "待修订版", version_digests[3])
        self.assertTrue(repair["ok"], repair)
        if via_agent:
            banner = self.service.auth.risk_banner(pid)
            self.assertEqual(banner["version"], "0.2.0")
            self.assertEqual(banner["content_sha256"], version_digests[2])
            rollback = self.service.rollback_project(pid)
            self.assertTrue(rollback["ok"], rollback)
            self.assertEqual(rollback["banner"]["version"], "0.1.0")
            self.assertEqual(rollback["content_sha256"], version_digests[1])
            self.assertFalse(rollback["banner"]["rollback_available"])
            self.assertEqual(self.kernel.active_instance(pid).plugin.evaluate(), 1)
            self.assertEqual(self.service.store.digest(pid), repair["project_digest"])

    def test_kernel_keeps_last_successful_instance(self):
        self._three_versions(via_agent=False)

    def test_agent_failure_does_not_roll_back_a_second_time(self):
        self._three_versions(via_agent=True)

    def test_failed_recovery_reads_inactive_status_instead_of_old_receipt(self):
        self._write_version(1)
        loaded = self.service.load_project(self.pid, confirm_callback=lambda _: True)
        self.assertTrue(loaded["ok"], loaded)
        self._write_version(2)

        def failed_reload(pid, *, content_sha256):
            self.manager.end(pid)
            return {"ok": False, "message": "恢复失败", "status": loaded["status"]}

        with patch.object(self.service.trial, "reload", failed_reload):
            failed = self.service.reload_project(self.pid, confirm_callback=lambda _: True)
        self.assertFalse(failed["ok"])
        self.assertFalse(failed["status"]["active"])
        self.assertFalse(failed["banner"]["version"])
        self.assertFalse(failed["banner"]["content_sha256"])
        self.assertFalse(failed["banner"]["rolled_back"])
        self.assertFalse(self.service.auth.gate_for(self.pid).loaded)
        self.assertEqual(self.service.check(self.pid)["version"], "0.2.0")

    def test_declined_reload_leaves_running_copy_and_edited_project_alone(self):
        old = self._write_version(1)
        self.assertTrue(self.service.load_project(self.pid, confirm_callback=lambda _: True)["ok"])
        before = self.kernel.active_instance(self.pid)
        edited = self._write_version(2)
        declined = self.service.reload_project(self.pid, confirm_callback=lambda _: False)
        self.assertFalse(declined["ok"])
        self.assertIs(self.kernel.active_instance(self.pid), before)
        self.assertEqual(self.manager.status(self.pid).content_sha256, old)
        self.assertEqual(self.service.store.digest(self.pid), edited)
        conflict = self.service.write_file(self.pid, "entry.py", "# stale", old)
        self.assertEqual(conflict["error_code"], "conflict")
        self.assertEqual(self.service.store.digest(self.pid), edited)


class AuthoringScopeTests(unittest.TestCase):
    pid = "lab_scope"
    action = "lab_scope:measure"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=root)
        self.addCleanup(self.kernel.shutdown)
        self.access = self.kernel.action_access
        self.service = ProjectService(root / "agent", authorization=AuthorizationManager("ask"))
        self.payload = json.loads(_manifest(self.pid, "0.1.0", "analysis:Plugin"))
        self.payload["description"] = "比较同一幅图上的两个选区"
        self.payload["contributes"] = {"agent_tools": [self.action]}

    def _write(self, payload, baseline=""):
        return self.service.write_file(self.pid, "plugin.json", json.dumps(payload), baseline)

    def _scope(self, scope, baseline):
        return self.service.set_action_scope(
            self.pid, self.action, scope, baseline=baseline, access=self.access
        )

    def test_first_non_default_entry_returns_manifest_baseline_and_no_implicit_permission(self):
        result = self._write(self.payload)
        self.assertTrue(result["ok"], result)
        read = self.service.read_file(self.pid, "plugin.json")
        self.assertEqual(result["file_digest"], read["file_digest"])
        self.assertEqual(result["project_digest"], read["project_digest"])
        parsed = json.loads(read["content"])
        self.assertEqual(parsed["requires_app"], ">=2.3.0,<3.0.0")
        self.assertEqual(parsed["action_access"], {"version": 1, "actions": {}})
        self.assertTrue(self._write(dict(self.payload, version="0.2.0"), result["file_digest"])["ok"])

    def test_scope_escalation_denied_on_create_write_edit_and_old_manifest_replay(self):
        raised = dict(self.payload, action_access={"version": 1, "actions": {self.action: "external"}})
        self.assertEqual(self._write(raised)["error_code"], "not_authorized")
        self.assertFalse(self.service.exists(self.pid))
        created = self._write(self.payload)
        digest = created["project_digest"]
        with self.access.invocation("internal", caller_id="test", session_id="scoped"):
            self.assertEqual(self._scope("external", digest)["error_code"], "not_authorized")
        for path in ("plugin.json", "PLUGIN.JSON"):
            denied = self.service.write_file(self.pid, path, json.dumps(raised), digest)
            self.assertEqual(denied["error_code"], "not_authorized")
            self.assertEqual(self.service.delete_file(self.pid, path, digest)["error_code"], "not_authorized")
        result = self._scope("internal", digest)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self._scope("external", digest)["error_code"], "conflict")
        read = self.service.read_file(self.pid, "plugin.json")
        self.assertEqual(self.service.edit_file(
            self.pid, "plugin.json", read["file_digest"],
            [{"old_text": '"internal"', "new_text": '"external"'}],
        )["error_code"], "not_authorized")
        self.assertEqual(self.service.store.digest(self.pid), read["project_digest"])
        narrowed = self._scope("manual", read["project_digest"])
        self.assertTrue(narrowed["ok"], narrowed)
        replay = self._write(json.loads(read["content"]), narrowed["project"]["digest"])
        self.assertEqual(replay["error_code"], "not_authorized")

    def test_rewrite_preserves_selected_action_but_new_and_recreated_ids_start_manual(self):
        created = self._write(self.payload)
        allowed = self._scope("internal", created["project_digest"])
        self.assertTrue(allowed["ok"], allowed)
        extra = "lab_scope:batch"
        self.payload["contributes"]["agent_tools"].append(extra)
        revision = self._write(self.payload, allowed["project"]["digest"])
        self.assertTrue(revision["ok"], revision)
        card = self.service.card_summary(self.pid, access=self.access)
        self.assertEqual(card["action_scopes"][self.action]["selected"], "internal")
        self.assertEqual(card["action_scopes"][extra]["selected"], "manual")
        removed = self._write(dict(self.payload, contributes={}), card["digest"])
        restored = self._write(self.payload, removed["project_digest"])
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(self.service.card_summary(
            self.pid, access=self.access
        )["action_scopes"][self.action]["selected"], "manual")

    def test_duplicate_names_keep_sources_distinct_and_reports_bound_to_content(self):
        created = self._write(self.payload)
        digest = created["project_digest"]
        self.service.reports[self.pid] = SelfTestReport(self.pid, digest, True, True)
        folder = self.kernel.data_root / "reference"
        folder.mkdir()
        (folder / "plugin.json").write_text(_manifest("lab_other", "1.2.0"), encoding="utf-8")
        (folder / "entry.py").write_text("class Plugin:\n    pass\n", encoding="utf-8")
        self.service.store.import_folder(folder)
        by_id = {row["project_id"]: row for row in self.service.find_project("试用样例")["matches"]}
        self.assertEqual(set(by_id), {self.pid, "lab_other"})
        self.assertNotEqual(by_id[self.pid]["source_label"], by_id["lab_other"]["source_label"])
        self.assertNotEqual(by_id[self.pid]["digest"], by_id["lab_other"]["digest"])
        self.assertIn("两个选区", by_id[self.pid]["preview"])
        self.assertEqual(self.service.card_summary(self.pid)["test"]["state"], "passed")
        changed = self._scope("internal", digest)
        self.assertEqual(changed["project"]["test"]["state"], "stale")
        self.assertNotEqual(changed["project"]["digest"], digest)
        self.assertNotIn(self.pid, self.service.reports)


class TemplateRoundTripTests(unittest.TestCase):
    def test_declared_selftests_run_before_and_after_distribution(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for kind in ("define_point", "denoise_method", "data_reader", "exporter"):
                with self.subTest(template=kind):
                    pid = f"lab_{kind}"
                    source = projects.scaffold_extension_project(root / "src" / pid, pid, template_kind=kind)
                    checked = projects.check_project_directory(source)
                    self.assertTrue(checked.ok, checked.problems)
                    self.assertTrue(checked.manifest.selftest.numeric)
                    self.assertTrue(checked.manifest.selftest.interaction)
                    built = packaging.build_package(source, root / "packages")
                    restored = root / "unpacked" / pid
                    verified = packaging.extract_archive(built.path, restored)
                    self.assertEqual(verified.manifest.id, pid)
                    for folder in (source, restored):
                        with self.subTest(stage=folder.parent.name):
                            report = selftest_runner.run_selftest(folder)
                            self.assertTrue(report.static_check_passed, report.details.get("static_problems"))
                            self.assertTrue(report.interaction_passed, report.details.get("interaction_error"))
                            self.assertTrue(report.numeric_passed, report.details.get("numeric_error"))
                            self.assertTrue(selftest_runner.content_bound_passed(report, folder))
                            if folder == source:
                                # 两份内容即便版本号相同，也不能共用一次通过记录。
                                entry = source / "entry.py"
                                original = entry.read_bytes()
                                entry.write_bytes(original + b"\n# edited\n")
                                self.assertFalse(selftest_runner.content_bound_passed(report, source))

    def test_build_rejects_missing_numeric_entry_even_with_valid_json(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = projects.scaffold_extension_project(
                root / "lab_broken", "lab_broken", template_kind="define_point"
            )
            declaration = source / "tests" / "selftest.json"
            spec = json.loads(declaration.read_text(encoding="utf-8"))
            spec["entry"] = "removed_numeric.py"
            declaration.write_text(json.dumps(spec), encoding="utf-8")
            with self.assertRaises(packaging.PackagingError):
                packaging.build_package(source, root / "packages")
            self.assertFalse(list((root / "packages").glob("*.bsplugin")))
