# -*- coding: utf-8 -*-
"""ProjectHost：制作工具、合成测试、热加载、插件卡片、用户操作与已加载插件动作。"""
from __future__ import annotations

import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.agent import tools as agent_tools
from bandscope.agent import sandbox
from bandscope.agent.tools import AUTHORING_TOOLS, PLUGIN_ACTION_TOOLS
from bandscope.app import agent_projects
from bandscope.app.agent_jobs import CancelToken, JobRunner
from bandscope.app.agent_projects import ProjectHost
from bandscope.app_metadata import APP_VERSION
from bandscope.extensions import api_reference
from bandscope.extensions.packaging import verify_archive
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.projects import ProjectStore
from tests.support.agent_oneshot import valid_verdict, verdict_environment
from tests.support.agent_projects import (
    FakeManager,
    FakeProjectRunner,
    FakeSession,
    make_store,
    project_root_env,
    real_window_stubs,
    selftest_files,
    simple_entry,
)
from tests.support.plugin_v6 import install_v6
from tests.support.plugins import (
    install_synthetic,
    make_plugin_archive,
    manifest_payload,
    read_registry,
)

CARD_FIELDS = {
    "project_id",
    "name",
    "version",
    "description",
    "digest",
    "status",
    "test",
    "installed_version",
    "trial_version",
    "next_version",
    "can_install",
    "can_update",
    "actions",
}


class HostBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-projects-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "plugin-projects"
        self.ext_root = self.base / "extensions"
        self._env = project_root_env(self.projects_root)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)
        self.manager = FakeManager(self.ext_root)
        self.session = FakeSession(self.manager)
        self.window = SimpleNamespace(plugin_session=self.session)
        self.host = ProjectHost(self.window)
        self.addCleanup(self.host.shutdown)
        self.store = make_store(self.projects_root, self.ext_root)

    def make_project(self, plugin_id, files=None, **kwargs):
        return self.store.create(plugin_id, files=files or {}, **kwargs)

    def call(self, name, args):
        return self.host.handlers()[name](args)

    def write_file(self, plugin_id, path, content, request_id="w", baseline=None, fix_of=None):
        if baseline is None:
            try:
                baseline = self.store.digest(plugin_id, path)
            except Exception:
                baseline = self.store.digest(plugin_id)
        args = {
            "project_id": plugin_id,
            "path": path,
            "content": content,
            "baseline": baseline,
            "request_id": request_id,
        }
        if fix_of:
            args["fix_of"] = fix_of
        return self.call("write_project_file", args)

    def assert_no_abs_path(self, payload):
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(str(self.base), text)
        self.assertNotIn(str(self.projects_root), text)
        self.assertNotIn(str(self.ext_root), text)


class ModuleAndApiTests(HostBase):
    def test_handlers_cover_authoring_and_plugin_tools_without_install_or_export(self):
        self.assertEqual(set(self.host.handlers()), set(AUTHORING_TOOLS))
        self.assertEqual(set(self.host.plugin_handlers()), set(PLUGIN_ACTION_TOOLS))
        self.assertEqual(len(self.host.handlers()), 11)
        for name in self.host.handlers():
            self.assertNotIn("install", name)
            self.assertNotIn("export", name)

    def test_module_imports_without_qt(self):
        repo = Path(__file__).resolve().parents[2]
        code = (
            "import sys;"
            "import bandscope.app.agent_projects, bandscope.extensions.api_reference;"
            "print(sum(1 for k in sys.modules if k == 'PyQt5' or k.startswith('PyQt5.')))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "0")

    def test_query_plugin_api_searches_offline_reference_and_sections(self):
        overview = self.call("query_plugin_api", {})
        self.assertTrue(overview["ok"])
        self.assertEqual(overview["count"], len(api_reference.SECTIONS))
        self.assertIn("sections", overview)
        self.assertTrue(all("title" in item for item in overview["sections"]))

        by_keyword = self.call("query_plugin_api", {"query": "numeric task"})
        self.assertTrue(by_keyword["ok"])
        self.assertGreaterEqual(by_keyword["count"], 1)
        self.assertEqual(by_keyword["sections"][0]["id"], "numeric_tasks")
        self.assertIn("PluginHostV6", by_keyword["sections"][0]["body"])
        self.assertTrue(by_keyword["sections"][0]["examples"])

        by_cn = self.call("query_plugin_api", {"query": "数值任务"})
        self.assertIn("numeric_tasks", [item["id"] for item in by_cn["sections"]])

        by_id = self.call("query_plugin_api", {"section": "manifest"})
        self.assertEqual(by_id["count"], 1)
        self.assertEqual(by_id["sections"][0]["id"], "manifest")
        body = by_id["sections"][0]["body"]
        self.assertIn("api_version", body)
        self.assertIn("API 6", body)

        by_title = self.call("query_plugin_api", {"section": "工程目录与合成自测约定"})
        self.assertEqual(by_title["count"], 1)
        self.assertEqual(by_title["sections"][0]["id"], "project_selftest")

        missing = self.call("query_plugin_api", {"query": "zzzz_no_such_topic"})
        self.assertTrue(missing["ok"])
        self.assertEqual(missing["count"], 0)
        self.assertIn("available", missing)
        self.assertIn("message", missing)

        bad = self.call("query_plugin_api", {"query": 123})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "invalid_arguments")

    def test_reference_examples_compile_and_cover_api6(self):
        ids = set(api_reference.section_ids())
        self.assertTrue({"manifest", "lifecycle", "panel", "settings", "analysis", "derived",
                         "volume_overlays", "actions_api6", "numeric_tasks", "results",
                         "host_api", "sandbox_trust", "project_selftest"} <= ids)
        python_examples = 0
        for section in api_reference.SECTIONS:
            for example in section.examples:
                if example.language == "python":
                    compile(example.code, section.id, "exec")
                    python_examples += 1
        self.assertGreaterEqual(python_examples, 6)
        actions = api_reference.get_section("actions_api6")
        self.assertIsNotNone(actions)
        self.assertIn("compute_numeric_action", actions.body)
        self.assertIn("API 6", actions.title)
        self.assertEqual(api_reference.search(query=None, section=None), [])
        project_section = api_reference.get_section("project_selftest")
        self.assertIn("created=true", project_section.body)
        self.assertIn("invalid_manifest", project_section.body)
        tools_section = api_reference.get_section("agent_tools")
        self.assertIn("baseline=", tools_section.body)
        self.assertIn("ProjectStore.create", tools_section.body)


class ProjectDiscoveryTests(HostBase):
    def test_list_and_find_include_uninstalled_and_report_missing_without_creating(self):
        self.make_project("alpha_demo", name="阿尔法演示", description="d1", version="1.0.0")
        time.sleep(0.01)
        self.make_project("alpha_ui", name="阿尔法界面", version="1.0.0")
        time.sleep(0.01)
        self.make_project("beta_tool", name="贝塔工具", version="2.0.0")
        archive = make_plugin_archive(
            self.base / "alpha.bsplugin",
            manifest=manifest_payload("alpha_demo", version="1.0.0"),
        )
        install_synthetic(archive, root=self.ext_root, app_version=APP_VERSION)

        listed = self.call("list_projects", {})
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 3)
        by_id = {item["project_id"]: item for item in listed["projects"]}
        self.assertTrue(by_id["alpha_demo"]["installed"])
        self.assertEqual(by_id["alpha_demo"]["installed_version"], "1.0.0")
        self.assertFalse(by_id["alpha_ui"]["installed"])
        self.assertEqual(by_id["alpha_ui"]["installed_version"], "")
        self.assertTrue(by_id["beta_tool"]["complete"])
        for item in listed["projects"]:
            self.assertIn("modified_at", item)
            self.assertIn("digest", item)
            self.assertNotIn("path", item)
        self.assert_no_abs_path(listed)

        ambiguous = self.call("find_project", {"name": "alpha"})
        self.assertTrue(ambiguous["ok"])
        self.assertEqual(ambiguous["status"], "ambiguous")
        self.assertEqual(ambiguous["selected"], "")
        self.assertEqual({item["project_id"] for item in ambiguous["matches"]},
                         {"alpha_demo", "alpha_ui"})
        self.assert_no_abs_path(ambiguous)

        unique = self.call("find_project", {"name": "阿尔法演示"})
        self.assertEqual(unique["status"], "found")
        self.assertEqual(unique["selected"], "alpha_demo")
        self.assertEqual(unique["count"], 1)
        self.assertEqual(unique["matches"][0]["installed_version"], "1.0.0")

        missing = self.call("find_project", {"name": "完全不存在"})
        self.assertTrue(missing["ok"])
        self.assertEqual(missing["status"], "not_found")
        self.assertEqual(missing["matches"], [])
        self.assertIn("不会自动创建", missing["message"])
        self.assertEqual(len(self.store.list()), 3)


class ProjectCreationTests(HostBase):
    def _manifest(self, plugin_id, **overrides):
        payload = {
            "id": plugin_id,
            "name": "能窗积分演示",
            "version": "0.1.0",
            "api_version": 6,
            "requires_app": APP_VERSION,
            "entry_point": "entry:Plugin",
            "capabilities": ["opacity_multiplier"],
            "description": "从对话创建",
        }
        payload.update(overrides)
        return payload

    def test_write_plugin_json_with_empty_baseline_creates_project(self):
        manifest = self._manifest("created_demo")
        content = json.dumps(manifest, ensure_ascii=False)
        args = {
            "project_id": "created_demo",
            "path": "plugin.json",
            "content": content,
            "baseline": "",
            "request_id": "create-1",
        }
        receipt = self.call("write_project_file", args)
        self.assertTrue(receipt["ok"], receipt)
        self.assertTrue(receipt["created"])
        self.assertEqual(receipt["project_id"], "created_demo")
        self.assertEqual(receipt["version"], "0.1.0")
        info = self.store.get("created_demo")
        self.assertEqual(receipt["digest"], info.digest)
        self.assertEqual(receipt["file_digest"], self.store.digest("created_demo", "plugin.json"))
        self.assertEqual(receipt["baseline"], receipt["file_digest"])
        self.assertGreaterEqual(receipt["revision"], 1)
        self.assertEqual(receipt["status"], "ok")
        self.assertTrue(receipt["check"]["ok"])
        self.assertTrue((self.projects_root / "created_demo" / "entry.py").is_file())
        self.assertTrue((self.projects_root / "created_demo" / "README.md").is_file())
        written = json.loads(
            (self.projects_root / "created_demo" / "plugin.json").read_text(encoding="utf-8")
        )
        self.assertEqual(written["name"], "能窗积分演示")
        self.assertEqual(written["version"], "0.1.0")
        self.assert_no_abs_path(receipt)

        replay = self.call("write_project_file", args)
        self.assertTrue(replay["ok"])
        self.assertTrue(replay["created"])
        self.assertTrue(replay.get("replayed"))

        manifest["description"] = "更新描述"
        updated = self.call("write_project_file", {
            "project_id": "created_demo", "path": "plugin.json",
            "content": json.dumps(manifest, ensure_ascii=False),
            "baseline": receipt["file_digest"], "request_id": "update-1",
        })
        self.assertTrue(updated["ok"], updated)
        self.assertFalse(updated.get("created"))
        self.assertEqual(
            json.loads((self.projects_root / "created_demo" / "plugin.json")
                       .read_text(encoding="utf-8"))["description"],
            "更新描述",
        )

    def test_missing_project_creation_requires_plugin_json_and_empty_baseline(self):
        content = json.dumps(self._manifest("missing_demo"), ensure_ascii=False)
        cases = [
            ("entry.py", ""),
            ("plugin.json", "0" * 64),
            ("other.json", ""),
            ("../escape.json", ""),
        ]
        for index, (path, baseline) in enumerate(cases):
            receipt = self.call("write_project_file", {
                "project_id": "missing_demo", "path": path, "content": content,
                "baseline": baseline, "request_id": f"miss-{index}",
            })
            self.assertFalse(receipt["ok"], receipt)
            self.assertEqual(receipt["error_code"], "not_found", (path, baseline, receipt))
            self.assertFalse((self.projects_root / "missing_demo").exists())
        self.make_project("exists_demo")
        conflict = self.call("write_project_file", {
            "project_id": "exists_demo", "path": "plugin.json",
            "content": json.dumps(self._manifest("exists_demo"), ensure_ascii=False),
            "baseline": "", "request_id": "exists-1",
        })
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error_code"], "conflict")

    def test_malformed_manifest_creation_reports_specific_gap(self):
        def create(project_id, content):
            receipt = self.call("write_project_file", {
                "project_id": project_id, "path": "plugin.json", "content": content,
                "baseline": "", "request_id": "bad-" + project_id,
            })
            self.assertFalse(receipt["ok"], receipt)
            self.assertEqual(receipt["error_code"], "invalid_manifest", receipt)
            self.assertFalse((self.projects_root / project_id).exists())
            self.assert_no_abs_path(receipt)
            return receipt

        invalid_json = create("bad_json_demo", "{not json")
        self.assertIn("JSON", invalid_json["message"])

        missing = create("bad_missing_demo", "{}")
        self.assertIn("缺少字段", missing["message"])
        self.assertIn("name", missing["message"])

        mismatch = create(
            "bad_id_demo",
            json.dumps(self._manifest("other_demo"), ensure_ascii=False),
        )
        self.assertIn("不一致", mismatch["message"])

        incompatible = create(
            "bad_compat_demo",
            json.dumps(self._manifest("bad_compat_demo", requires_app=">=999.0.0"),
                       ensure_ascii=False),
        )
        self.assertIn("不兼容", incompatible["message"])

        self.assertNotIn("bad_json_demo", [i.plugin_id for i in self.store.list()])


class ProjectReadWriteTests(HostBase):
    def test_read_write_delete_baseline_conflict_and_escape(self):
        self.make_project("demo_app", files={"notes.txt": "one\n"})
        read = self.call("read_project_file", {"project_id": "demo_app", "path": "notes.txt"})
        self.assertTrue(read["ok"])
        self.assertEqual(read["content"], "one\n")
        self.assertEqual(read["project_id"], "demo_app")
        self.assertEqual(read["version"], "1.0.0")
        self.assertEqual(read["digest"], self.store.digest("demo_app"))
        file_digest = self.store.digest("demo_app", "notes.txt")
        self.assertEqual(read["file_digest"], file_digest)
        self.assertEqual(read["baseline"], file_digest)
        self.assert_no_abs_path(read)

        written = self.write_file("demo_app", "notes.txt", "two\n", "w1", file_digest)
        self.assertTrue(written["ok"], written)
        self.assertEqual(written["file_digest"], self.store.digest("demo_app", "notes.txt"))
        self.assertEqual(written["baseline"], written["file_digest"])
        self.assertEqual(written["digest"], self.store.digest("demo_app"))
        self.assertEqual(written["status"], "ok")
        self.assertGreaterEqual(written["revision"], 2)
        self.assertIn("check", written)
        self.assert_no_abs_path(written)

        replay = self.write_file("demo_app", "notes.txt", "two\n", "w1", file_digest)
        self.assertTrue(replay["ok"])
        self.assertTrue(replay.get("replayed"))
        conflict_request = self.write_file("demo_app", "notes.txt", "other\n", "w1", file_digest)
        self.assertFalse(conflict_request["ok"])
        self.assertEqual(conflict_request["error_code"], "request_conflict")

        stale = self.write_file("demo_app", "notes.txt", "three\n", "w2", file_digest)
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error_code"], "conflict")
        self.assertFalse(stale["executed"])
        self.assertEqual(stale["project_id"], "demo_app")
        self.assertEqual(stale["path"], "notes.txt")
        self.assertEqual(stale["baseline"], file_digest)
        self.assertTrue(stale["current_file_digest"])
        self.assertTrue(stale["differences"])
        self.assertEqual(stale["differences"][0]["kind"], "modified")
        self.assertIn("two", stale["diff"])
        self.assertIn("-one", stale["diff"])
        self.assertTrue(stale["message"])
        self.assertEqual((self.projects_root / "demo_app" / "notes.txt").read_text(encoding="utf-8"), "two\n")
        self.assert_no_abs_path(stale)

        target = self.projects_root / "demo_app" / "notes.txt"
        target.write_bytes(b"external\n")
        external = self.write_file(
            "demo_app", "notes.txt", "four\n", "w3", written["file_digest"]
        )
        self.assertEqual(external["error_code"], "conflict")
        self.assertIn("external", external["diff"])
        self.assertEqual(target.read_text(encoding="utf-8"), "external\n")
        fresh = self.call("read_project_file", {"project_id": "demo_app", "path": "notes.txt"})
        self.assertEqual(fresh["content"], "external\n")
        fixed = self.write_file("demo_app", "notes.txt", "four\n", "w4", fresh["baseline"])
        self.assertTrue(fixed["ok"], fixed)
        self.assertEqual(target.read_text(encoding="utf-8"), "four\n")

        new_file = self.write_file("demo_app", "sub/new.py", "VALUE = 1\n", "w5",
                                   self.store.digest("demo_app"))
        self.assertTrue(new_file["ok"], new_file)
        self.assertTrue((self.projects_root / "demo_app" / "sub" / "new.py").is_file())

        deleted = self.call("delete_project_file", {
            "project_id": "demo_app", "path": "notes.txt",
            "baseline": fixed["file_digest"], "request_id": "d1",
        })
        self.assertTrue(deleted["ok"], deleted)
        self.assertTrue(deleted["deleted"])
        self.assertFalse(target.exists())
        self.assertEqual(deleted["digest"], self.store.digest("demo_app"))
        again = self.call("delete_project_file", {
            "project_id": "demo_app", "path": "notes.txt", "request_id": "d2",
        })
        self.assertEqual(again["error_code"], "not_found")

        for bad_path in ("../outside.txt", "a/../../outside.txt",
                         str(self.base / "outside.txt"), "C:\\evil\\escape.py"):
            escaped = self.call("write_project_file", {
                "project_id": "demo_app", "path": bad_path, "content": "x",
                "baseline": deleted["digest"], "request_id": "esc-" + bad_path,
            })
            self.assertFalse(escaped["ok"], bad_path)
            self.assertIn(escaped["error_code"], ("escape", "invalid_arguments"), escaped)
            self.assert_no_abs_path(escaped)
        self.assertFalse((self.base / "outside.txt").exists())

        missing_project = self.call("read_project_file", {"project_id": "no_such", "path": "x.py"})
        self.assertEqual(missing_project["error_code"], "not_found")
        missing_file = self.call("read_project_file", {"project_id": "demo_app", "path": "missing.py"})
        self.assertEqual(missing_file["error_code"], "not_found")
        self.make_project("binary_app", files={"blob.bin": b"\xff\xfe\x00"})
        binary = self.call("read_project_file", {"project_id": "binary_app", "path": "blob.bin"})
        self.assertEqual(binary["error_code"], "binary")

    def test_diff_project_shows_latest_change_and_filters_path(self):
        self.make_project("diff_app", files={"a.py": "VALUE = 1\n", "keep.txt": "k\n"})
        changed = self.write_file("diff_app", "a.py", "VALUE = 2\n", "w1")
        self.assertTrue(changed["ok"], changed)
        diff = self.call("diff_project", {"project_id": "diff_app"})
        self.assertTrue(diff["ok"])
        self.assertFalse(diff["identical"])
        self.assertIn("a.py", [item["path"] for item in diff["changes"]])
        self.assertIn("-VALUE = 1", diff["diff"])
        self.assertIn("+VALUE = 2", diff["diff"])
        self.assertEqual(diff["version"], "1.0.0")
        self.assertEqual(diff["digest"], self.store.digest("diff_app"))
        self.assert_no_abs_path(diff)

        only = self.call("diff_project", {"project_id": "diff_app", "path": "a.py"})
        self.assertFalse(only["identical"])
        self.assertEqual([item["path"] for item in only["changes"]], ["a.py"])
        none = self.call("diff_project", {"project_id": "diff_app", "path": "keep.txt"})
        self.assertTrue(none["ok"])
        self.assertTrue(none["identical"])
        self.assertEqual(none["diff"], "")
        escaped = self.call("diff_project", {"project_id": "diff_app", "path": "../x"})
        self.assertFalse(escaped["ok"])
        self.assertEqual(escaped["error_code"], "escape")


class CheckAndLoadPreconditionTests(HostBase):
    def test_check_project_reports_static_results_without_importing(self):
        self.make_project("check_demo", files={"extra.py": "X = 1\n"})
        checked = self.call("check_project", {"project_id": "check_demo"})
        self.assertTrue(checked["ok"], checked)
        self.assertEqual(checked["status"], "passed")
        self.assertTrue(checked["passed"])
        self.assertEqual(checked["errors"], [])
        self.assertEqual(checked["version"], "1.0.0")
        self.assertEqual(checked["digest"], self.store.digest("check_demo"))
        self.assert_no_abs_path(checked)

        self.make_project("no_import_demo", files={
            "entry.py": (
                "raise RuntimeError('check must not import')\n"
                "from bandscope.extensions.api import Plugin as Base\n"
                "class Plugin(Base):\n"
                "    def create_panel(self, host):\n"
                "        return None\n"
            )
        })
        not_imported = self.call("check_project", {"project_id": "no_import_demo"})
        self.assertTrue(not_imported["ok"], not_imported)

        self.make_project("syntax_bad", files={"entry.py": "def broken(:\n"})
        failed = self.call("check_project", {"project_id": "syntax_bad"})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "check_failed")
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["passed"])
        self.assertFalse(failed["executed"])
        self.assertTrue(failed["errors"])
        self.assert_no_abs_path(failed)

        missing = self.call("check_project", {"project_id": "missing_demo"})
        self.assertEqual(missing["error_code"], "not_found")

    def test_check_failure_blocks_load_and_state_rules_apply(self):
        self.make_project("syntax_bad", files={"entry.py": "def broken(:\n"})
        blocked = self.call("load_project", {"project_id": "syntax_bad", "request_id": "b1"})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error_code"], "check_failed")
        self.assertFalse(blocked["executed"])
        self.assertTrue(blocked["errors"])
        self.assertEqual(self.session.replacements, [])
        self.assertIsNone(self.manager.record("syntax_bad"))
        self.assertFalse((self.ext_root / "registry.json").exists())

        self.make_project("good_trial", files={"entry.py": simple_entry()})
        not_loaded = self.call("reload_project", {"project_id": "good_trial"})
        self.assertFalse(not_loaded["ok"])
        self.assertEqual(not_loaded["error_code"], "not_loaded")
        self.assertFalse(not_loaded["executed"])

        self.make_project("explodes", files={"entry.py": simple_entry(fail=True)})
        failed = self.call("load_project", {"project_id": "explodes", "request_id": "l1"})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "load_failed")
        self.assertEqual(failed["trial_state"], "failed")
        self.assertEqual(failed["state"], "not_running")
        self.assertFalse(failed["active"])
        self.assertTrue(failed["retryable"])
        self.assertEqual(failed["retry"], {"tool": "reload_project", "project_id": "explodes"})
        self.assertIn("panel boom", failed["message"])
        self.assertTrue(failed["trial"]["message"])
        card = self.host.card_data("explodes")
        self.assertEqual(card["status"], "failed")
        self.assertNotIn("restore", card["actions"])
        self.assertNotIn("restore_previous", card["actions"])
        self.assertIn("reload", card["actions"])
        self.assertIn("end_trial", card["actions"])
        self.assert_no_abs_path(failed)


def wait_until(predicate, timeout=5.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class BlockingProjectRunner:
    """等待用例可被取消探测打断，并记录是否终止与关闭。"""

    def __init__(self):
        self.calls = []
        self.closed = False
        self.waiting = threading.Event()
        self.terminated = False
        self.seconds = 20.0
        self._root = Path(tempfile.mkdtemp(prefix="blocking-project-runner-"))

    @contextmanager
    def workdir(self):
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self._root))
        try:
            yield work
        finally:
            shutil.rmtree(str(work), ignore_errors=True)

    def start(self, work, seconds):
        self.calls.append({"work": Path(work), "seconds": float(seconds)})
        self.seconds = float(seconds)
        return len(self.calls) - 1

    def wait(self, handle, cancelled=None):
        self.waiting.set()
        deadline = time.monotonic() + max(0.001, self.seconds)
        while time.monotonic() < deadline:
            flag = getattr(cancelled, "cancelled", None)
            if flag is not None:
                value = flag() if callable(flag) else flag
            elif callable(cancelled):
                value = cancelled()
            else:
                value = False
            if value:
                self.terminated = True
                return {"state": "terminated", "exit_code": 50}
            time.sleep(0.005)
        return {"state": "terminated", "exit_code": 50}

    def close(self):
        self.closed = True
        shutil.rmtree(str(self._root), ignore_errors=True)


class SyntheticTestTests(HostBase):
    def _patched(self, handler=None, *, isolation=None):
        runners = []

        def factory():
            runner = FakeProjectRunner(handler)
            runners.append(runner)
            return runner

        if isolation is None:
            isolation = {"ok": True, "reason": "verified", "detail": ""}
        patches = [patch.object(agent_projects, "_isolation_state", return_value=isolation)]
        if isolation.get("ok"):
            patches.append(patch.object(agent_projects, "_default_test_runner", side_effect=factory))
        else:
            patches.append(patch.object(
                agent_projects, "_default_test_runner",
                side_effect=AssertionError("runner must not start when isolation is unavailable"),
            ))
        return patches, runners

    def test_test_project_pass_failure_digest_binding_and_fake_runner(self):
        self.make_project("selftest_demo", files=selftest_files())
        before = self.host.card_data("selftest_demo")
        self.assertEqual(before["test"]["state"], "not_run")
        self.assertIn("source", before["actions"])

        patches, runners = self._patched()
        with patches[0], patches[1]:
            passed = self.call("test_project", {"project_id": "selftest_demo", "request_id": "t1"})
            self.assertTrue(passed["ok"], passed)
            self.assertEqual(passed["status"], "passed")
            self.assertEqual(passed["state"], "passed")
            self.assertTrue(passed["passed"])
            self.assertTrue(passed["executed"])
            self.assertEqual(passed["project_id"], "selftest_demo")
            self.assertEqual(passed["version"], "1.0.0")
            self.assertEqual(passed["digest"], self.store.digest("selftest_demo"))
            self.assertEqual(len(passed["samples"]), 1)
            self.assertTrue(passed["samples"][0]["ok"])
            self.assertIn("已通过 1/1", passed["detail"])
            self.assertEqual(len(runners), 1)
            self.assertEqual(len(runners[0].calls), 1)
            self.assertTrue(runners[0].closed)
            self.assert_no_abs_path(passed)

            replay = self.call("test_project", {"project_id": "selftest_demo", "request_id": "t1"})
            self.assertTrue(replay.get("replayed"))
            self.assertEqual(len(runners), 1)

            card = self.host.card_data("selftest_demo")
            self.assertEqual(card["test"]["state"], "passed")
            self.assertIn("已通过", card["test"]["detail"])

            wrong = json.dumps({
                "schema": 1,
                "tests": [{
                    "name": "bad_expected",
                    "inputs": {"x": [0.0, 1.0], "y": [0.0, 1.0],
                               "data": [[1.0, 2.0], [3.0, 4.0]]},
                    "params": {"low": 0.5, "high": 1.0},
                    "expected": {"x": [0.0, 1.0], "y": [0.0, 0.0]},
                }],
            })
            written = self.write_file("selftest_demo", "tests/selftest.json", wrong, "w1")
            self.assertTrue(written["ok"], written)
            reset = self.host.card_data("selftest_demo")
            self.assertEqual(reset["test"]["state"], "not_run")

            failed = self.call("test_project", {"project_id": "selftest_demo", "request_id": "t2"})
            self.assertFalse(failed["ok"])
            self.assertEqual(failed["error_code"], "test_failed")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["state"], "failed")
            self.assertFalse(failed["passed"])
            self.assertTrue(failed["executed"])
            self.assertFalse(failed["samples"][0]["ok"])
            self.assertIn("bad_expected", failed["detail"])
            self.assertEqual(self.host.card_data("selftest_demo")["test"]["state"], "failed")

    def test_plugin_exception_and_worker_output_shape_are_concise_failures(self):
        self.make_project("error_demo", files=selftest_files(
            entry="def run(inputs, params):\n    raise ValueError('boom')\n"
        ))
        patches, runners = self._patched()
        with patches[0], patches[1]:
            failed = self.call("test_project", {"project_id": "error_demo", "request_id": "e1"})
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["error_code"], "test_failed")
        sample = failed["samples"][0]
        self.assertEqual(sample["error_code"], "plugin_error")
        self.assertEqual(sample["exception"], "ValueError")
        self.assertIn("boom", sample["message"])
        self.assertIn("ValueError", failed["detail"])

        self.make_project("shape_demo", files=selftest_files())

        def wrong_shape(work, request):
            meta = np.array(json.dumps({"units": {}}))
            np.savez(str(work / "result.npz"), __meta__=meta,
                     x=np.array([0.0, 1.0]), y=np.array([2.0]))
            return {"state": "exited", "exit_code": 0}

        patches, runners = self._patched(handler=wrong_shape)
        with patches[0], patches[1]:
            failed = self.call("test_project", {"project_id": "shape_demo", "request_id": "s1"})
        self.assertFalse(failed["ok"])
        sample = failed["samples"][0]
        self.assertEqual(sample["error_code"], "worker_output_bad_shape")
        self.assertEqual(sample["details"]["field"], "y")
        self.assertIn("worker_output_bad_shape", failed["detail"])

    def test_no_numeric_tests_reports_static_checks_not_fake_pass(self):
        self.make_project("plain_demo", files={"extra.py": "X = 1\n"})
        patches, runners = self._patched()
        with patches[0], patches[1]:
            receipt = self.call("test_project", {"project_id": "plain_demo", "request_id": "n1"})
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "not_run")
        self.assertEqual(receipt["state"], "not_run")
        self.assertFalse(receipt["passed"])
        self.assertFalse(receipt["executed"])
        self.assertEqual(receipt["checks"], [{"name": "static_check", "ok": True}])
        self.assertIn("未声明数值测试", receipt["detail"])
        self.assertIn("静态检查", receipt["detail"])
        self.assertEqual(runners, [])
        card = self.host.card_data("plain_demo")
        self.assertEqual(card["test"]["state"], "not_run")
        self.assertIn("静态检查", card["test"]["detail"])

    def test_isolation_unavailable_reports_not_run_and_never_runs_python(self):
        self.make_project("isolated_demo", files=selftest_files())
        isolation = {
            "ok": False,
            "reason": "verification_missing",
            "detail": "no isolation verification verdict for this environment",
        }
        patches, runners = self._patched(isolation=isolation)
        with patches[0], patches[1]:
            receipt = self.call("test_project", {"project_id": "isolated_demo", "request_id": "i1"})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error_code"], "isolation_unavailable")
        self.assertEqual(receipt["status"], "not_run")
        self.assertEqual(receipt["state"], "not_run")
        self.assertFalse(receipt["passed"])
        self.assertFalse(receipt["executed"])
        self.assertEqual(receipt["reason"], "verification_missing")
        self.assertIn("不会改用普通 Python", receipt["message"])
        self.assertEqual(runners, [])
        card = self.host.card_data("isolated_demo")
        self.assertEqual(card["test"]["state"], "not_run")
        self.assertIn("未运行", card["test"]["detail"])
        self.assertIn("verification_missing", card["test"]["detail"])

    def test_background_selftest_matches_sync_and_reports_progress(self):
        self.make_project("bg_selftest", files=selftest_files())
        patches, runners = self._patched()
        with patches[0], patches[1]:
            sync = self.call("test_project", {"project_id": "bg_selftest", "request_id": "sync1"})
            early, plan = self.host.prepare_test_project({"project_id": "bg_selftest"})
            self.assertIsNone(early)
            self.assertIsNotNone(plan)
            runner = JobRunner()
            handle = runner.submit(
                lambda token, progress: self.host.run_test_project_cases(
                    plan, cancel_token=token, progress=progress),
                kind="selftest",
                session_id="session-a",
                task_id="task-a",
                batch_id="batch-a",
            )
            delivered = []

            def drain_once():
                delivered.extend(runner.drain())
                return bool(delivered)

            self.assertTrue(wait_until(drain_once))
            self.assertEqual(delivered, [handle])
            outcome = handle.result
            self.assertFalse(outcome["cancelled"])
            background = self.host.finish_test_project(plan, outcome)
        self.assertEqual(handle.progress, 1.0)
        self.assertIn("已完成", handle.message)
        expected = {key: value for key, value in sync.items() if key != "request_id"}
        actual = {key: value for key, value in background.items() if key != "request_id"}
        self.assertEqual(actual, expected)
        self.assertTrue(background["passed"])
        self.assertEqual(len(runners), 2)
        self.assertTrue(all(item.closed for item in runners))

    def test_background_selftest_cancel_interrupts_wait_and_closes_runner(self):
        self.make_project("cancel_demo", files=selftest_files())
        built = []

        def factory():
            runner = BlockingProjectRunner()
            built.append(runner)
            return runner

        patches, _runners = self._patched()
        token = CancelToken()
        with patches[0], patch.object(agent_projects, "_default_test_runner", side_effect=factory):
            receipt, plan = self.host.prepare_test_project({"project_id": "cancel_demo"})
            self.assertIsNone(receipt)
            outcome = {}

            def work():
                outcome["value"] = self.host.run_test_project_cases(plan, cancel_token=token)

            thread = threading.Thread(target=work, daemon=True)
            started = time.monotonic()
            thread.start()
            self.assertTrue(wait_until(lambda: bool(built)))
            self.assertTrue(built[0].waiting.wait(3.0))
            token.cancel()
            thread.join(2.0)
            elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive())
        self.assertLess(elapsed, 2.0)
        self.assertTrue(built[0].terminated)
        self.assertTrue(built[0].closed)
        result = outcome["value"]
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["samples"][0]["error_code"], "cancelled")
        final = self.host.finish_test_project(plan, result)
        self.assertFalse(final["ok"])
        self.assertEqual(final["error_code"], "cancelled")
        self.assertEqual(final["state"], "cancelled")
        self.assertEqual(final["project_id"], "cancel_demo")
        self.assertEqual(self.host.card_data("cancel_demo")["test"]["state"], "not_run")

    def test_invalid_selftest_declaration_is_reported(self):
        self.make_project("bad_selftest", files={"tests/selftest.json": "{not json"})
        patches, runners = self._patched()
        with patches[0], patches[1]:
            receipt = self.call("test_project", {"project_id": "bad_selftest"})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["error_code"], "invalid_selftest")
        self.assertEqual(receipt["status"], "failed")
        self.assertFalse(receipt["executed"])
        self.assertIn("selftest.json", receipt["detail"])
        self.assertEqual(self.host.card_data("bad_selftest")["test"]["state"], "failed")


class TrialHostTests(HostBase):
    def test_load_reload_rollback_rules_and_no_registry_side_effects(self):
        self.make_project("trial_demo", files={"entry.py": simple_entry(marker="one")})
        first = self.call("load_project", {"project_id": "trial_demo", "request_id": "l1"})
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["status"], "loaded")
        self.assertEqual(first["trial_state"], "loaded")
        self.assertEqual(first["state"], "running")
        self.assertEqual(first["version"], "1.0.0")
        self.assertEqual(first["digest"], self.store.digest("trial_demo"))
        self.assertEqual(first["active_version"], "1.0.0")
        self.assertTrue(first["trial"]["active"])
        record = self.manager.record("trial_demo")
        self.assertEqual(record.origin, "sandbox")
        self.assertTrue(record.ready)
        self.assertFalse((self.ext_root / "registry.json").exists())
        self.assertEqual(self.store.build_history("trial_demo")["installs"], {})
        self.assert_no_abs_path(first)

        again = self.call("load_project", {"project_id": "trial_demo", "request_id": "l2"})
        self.assertFalse(again["ok"])
        self.assertEqual(again["error_code"], "already_loaded")
        self.assertFalse(again["executed"])
        self.assertEqual(len(self.session.replacements), 1)

        card = self.host.card_data("trial_demo")
        self.assertEqual(card["status"], "loaded")
        self.assertTrue({"open", "reload", "restore", "restore_previous", "end_trial",
                         "source", "diff", "folder", "open_dir", "install", "export"}
                        <= set(card["actions"]))
        self.assertEqual(card["digest"], self.store.digest("trial_demo"))

        old_digest = first["digest"]
        old_instance = self.manager.record("trial_demo").instance
        broken = self.write_file("trial_demo", "entry.py", simple_entry(fail=True, marker="two"), "w1")
        self.assertTrue(broken["ok"], broken)
        self.assertEqual(self.host.card_data("trial_demo")["test"]["state"], "not_run")

        rolled = self.call("reload_project", {"project_id": "trial_demo", "request_id": "r1"})
        self.assertFalse(rolled["ok"])
        self.assertEqual(rolled["error_code"], "load_failed")
        self.assertEqual(rolled["trial_state"], "rolled_back")
        self.assertTrue(rolled["restored_previous"])
        self.assertTrue(rolled["retryable"])
        self.assertEqual(rolled["active_version"], "1.0.0")
        self.assertEqual(rolled["active_digest"], old_digest)
        self.assertEqual(rolled["state"], "running")
        self.assertIn("恢复上一版", rolled["message"])
        restored_record = self.manager.record("trial_demo")
        self.assertTrue(restored_record.ready)
        self.assertIsNotNone(restored_record.instance)
        self.assertIn("trial_demo", self.session.released)
        status = self.host._trial_status("trial_demo")
        self.assertEqual(status.state, "running")
        self.assertEqual(status.version, "1.0.0")
        self.assertEqual(self.host.card_data("trial_demo")["status"], "loaded")
        self.assert_no_abs_path(rolled)

        fixed = self.write_file("trial_demo", "entry.py", simple_entry(marker="three"), "w2")
        self.assertTrue(fixed["ok"], fixed)
        reloaded = self.call("reload_project", {"project_id": "trial_demo", "request_id": "r2"})
        self.assertTrue(reloaded["ok"], reloaded)
        self.assertEqual(reloaded["status"], "reloaded")
        self.assertEqual(reloaded["digest"], self.store.digest("trial_demo"))
        self.assertEqual(reloaded["active_digest"], reloaded["digest"])
        # load 1 次 + 失败重载（尝试新实例 + 回滚上一版）2 次 + 成功重载 1 次。
        self.assertEqual(len(self.session.replacements), 4)
        self.assertEqual(self.host._trial_status("trial_demo").state, "running")
        self.assert_no_abs_path(reloaded)

        # 修复首次加载失败后可以重新加载；旧实例失败后仍如实报告未运行与重试入口。
        self.make_project("broken_demo", files={"entry.py": simple_entry(fail=True)})
        failed = self.call("load_project", {"project_id": "broken_demo", "request_id": "b1"})
        self.assertEqual(failed["error_code"], "load_failed")
        self.assertEqual(failed["state"], "not_running")
        self.assertFalse(failed["active"])
        self.assertIn("retry", failed)
        self.assertEqual(self.host.card_data("broken_demo")["status"], "failed")
        fixed_broken = self.write_file("broken_demo", "entry.py", simple_entry(), "w3")
        self.assertTrue(fixed_broken["ok"], fixed_broken)
        retried = self.call("reload_project", {"project_id": "broken_demo", "request_id": "b2"})
        self.assertTrue(retried["ok"], retried)
        self.assertEqual(retried["status"], "reloaded")

    def test_user_trial_actions_open_reload_restore_end_and_shutdown(self):
        self.make_project("user_trial", files={"entry.py": simple_entry(marker="one")})
        loaded = self.call("load_project", {"project_id": "user_trial", "request_id": "l1"})
        self.assertTrue(loaded["ok"], loaded)

        no_opener = self.host.user_action("card-1", "open", project_id="user_trial")
        self.assertFalse(no_opener["ok"])
        self.assertEqual(no_opener["error_code"], "no_panel")
        self.session.open_plugin_panel = lambda plugin_id: True
        opened = self.host.user_action("card-1", "open", project_id="user_trial")
        self.assertTrue(opened["ok"], opened)
        self.assertTrue(opened["opened"])
        self.assertEqual(opened["active_version"], "1.0.0")
        self.session.open_plugin_panel = lambda plugin_id: False
        refused = self.host.user_action("card-1", "open", project_id="user_trial")
        self.assertEqual(refused["error_code"], "open_failed")

        broken = self.write_file("user_trial", "entry.py", simple_entry(fail=True, marker="two"), "w1")
        self.assertTrue(broken["ok"], broken)
        reloaded = self.host.user_action("card-1", "reload", project_id="user_trial")
        self.assertFalse(reloaded["ok"])
        self.assertEqual(reloaded["error_code"], "reload_failed")
        self.assertEqual(reloaded["trial_state"], "rolled_back")
        self.assertTrue(reloaded["restored_previous"])

        restored = self.host.user_action("card-1", "restore", project_id="user_trial")
        self.assertTrue(restored["ok"], restored)
        self.assertEqual(restored["status"], "restored")
        restored_alias = self.host.user_action("card-1", "restore_previous", project_id="user_trial")
        self.assertTrue(restored_alias["ok"], restored_alias)
        self.assertEqual(restored_alias["status"], "restored")

        ended = self.host.user_action("card-1", "end_trial", project_id="user_trial")
        self.assertTrue(ended["ok"], ended)
        self.assertEqual(ended["status"], "not_loaded")
        self.assertEqual(ended["trial_state"], "ended")
        self.assertTrue(ended["source_preserved"])
        self.assertIsNotNone(self.store.get("user_trial"))
        self.assertEqual(self.host._trial_status("user_trial").state, "idle")
        self.assertEqual(self.host.card_data("user_trial")["status"], "not_loaded")
        after_end = self.host.user_action("card-1", "reload", project_id="user_trial")
        self.assertEqual(after_end["error_code"], "not_loaded")

        reopened = self.call("reload_project", {"project_id": "user_trial"})
        self.assertEqual(reopened["error_code"], "not_loaded")
        self.call("load_project", {"project_id": "user_trial", "request_id": "l2"})
        self.host.shutdown()
        self.assertEqual(self.host._trial_status("user_trial").state, "idle")

    def test_plugin_action_run_marks_running_trial(self):
        self.make_project("trial_action", files={"entry.py": simple_entry()})
        self.assertTrue(self.call("load_project", {"project_id": "trial_action"})["ok"])
        receipt = self.host.run_plugin_action({
            "action_id": "plugin:trial_action:demo",
            "request_id": "run1",
        })
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(len(self.session.run_calls), 1)
        self.assertTrue(self.session.run_calls[0]["trial"])
        self.assertEqual(self.session.run_calls[0]["request_id"], "run1")


class UserActionTests(HostBase):
    def test_card_install_update_export_source_diff_folder_and_errors(self):
        self.make_project("share_demo", files={"entry.py": simple_entry(), "extra.txt": "v1\n"})
        manager = PluginManager(root=self.ext_root)
        self.addCleanup(manager.shutdown)
        manager.startup()
        session = FakeSession(manager)
        window = SimpleNamespace(plugin_session=session)
        host = ProjectHost(window)
        self.addCleanup(host.shutdown)

        card = host.card_data("share_demo")
        self.assertEqual(set(card), CARD_FIELDS)
        self.assertNotIn("id", card)
        self.assertEqual(card["project_id"], "share_demo")
        self.assertEqual(card["version"], "1.0.0")
        self.assertEqual(card["status"], "not_loaded")
        self.assertEqual(set(card["test"]), {"state", "detail"})
        self.assertEqual(card["test"]["state"], "not_run")
        self.assertEqual(card["installed_version"], "")
        self.assertEqual(card["trial_version"], "")
        self.assertEqual(card["next_version"], "1.0.0")
        self.assertTrue(card["can_install"])
        self.assertFalse(card["can_update"])
        self.assertEqual(card["digest"], self.store.digest("share_demo"))
        self.assertIn("install", card["actions"])
        self.assertIn("export", card["actions"])
        self.assertNotIn("reload", card["actions"])
        self.assertNotIn("open", card["actions"])
        self.assert_no_abs_path(card)

        installed = host.user_action("c1", "install", project_id="share_demo")
        self.assertTrue(installed["ok"], installed)
        self.assertEqual(installed["action"], "install")
        self.assertEqual(installed["kind"], "install")
        self.assertEqual(installed["label"], "安装")
        self.assertEqual(installed["version"], "1.0.0")
        self.assertEqual(installed["installed_version"], "1.0.0")
        self.assertEqual(installed["next_start_version"], "1.0.0")
        self.assertEqual(installed["trial_version"], "")
        self.assertFalse(installed["bumped"])
        self.assertIn("下次启动", installed["message"])
        self.assertIn("试用版本", installed["message"])
        registry = read_registry(self.ext_root)
        self.assertEqual(registry["plugins"]["share_demo"]["desired"]["version"], "1.0.0")
        self.assert_no_abs_path(installed)

        card = host.card_data("share_demo")
        self.assertEqual(card["installed_version"], "1.0.0")
        self.assertEqual(card["trial_version"], "")
        self.assertEqual(card["next_version"], "1.0.0")
        self.assertFalse(card["can_install"])
        self.assertFalse(card["can_update"])
        self.assertNotIn("install", card["actions"])

        changed = self.write_file("share_demo", "extra.txt", "v2\n", "w1")
        self.assertTrue(changed["ok"], changed)
        card = host.card_data("share_demo")
        self.assertTrue(card["can_update"])
        self.assertIn("install", card["actions"])

        updated = host.user_action("c2", "install", project_id="share_demo")
        self.assertTrue(updated["ok"], updated)
        self.assertEqual(updated["kind"], "update")
        self.assertEqual(updated["label"], "更新安装")
        self.assertTrue(updated["bumped"])
        self.assertEqual(updated["declared_version"], "1.0.0")
        self.assertEqual(updated["version"], "1.0.1")
        self.assertEqual(updated["next_start_version"], "1.0.1")
        self.assertEqual(updated["bumped_from"], "1.0.0")
        self.assertIn("1.0.0", updated["message"])
        self.assertIn("1.0.1", updated["message"])
        registry = read_registry(self.ext_root)
        self.assertEqual(registry["plugins"]["share_demo"]["desired"]["version"], "1.0.1")
        card = host.card_data("share_demo")
        self.assertEqual(card["installed_version"], "1.0.1")
        self.assertEqual(card["version"], "1.0.1")
        self.assertEqual(card["trial_version"], "")
        self.assertEqual(card["next_version"], "1.0.1")
        self.assertFalse(card["can_update"])
        self.assert_no_abs_path(updated)

        out_path = self.base / "export" / "share_demo.bsplugin"
        with patch.object(host, "_choose_export_path", return_value=str(out_path)):
            exported = host.user_action("c3", "export", project_id="share_demo")
        self.assertTrue(exported["ok"], exported)
        self.assertEqual(exported["file_name"], "share_demo.bsplugin")
        self.assertEqual(exported["version"], "1.0.1")
        self.assertFalse(exported["bumped"])
        self.assertTrue(out_path.is_file())
        self.assertNotIn(str(self.base), json.dumps(exported, ensure_ascii=False))
        with zipfile.ZipFile(out_path) as archive:
            names = set(archive.namelist())
        self.assertIn("plugin.json", names)
        self.assertIn("entry.py", names)
        self.assertIn("extra.txt", names)
        manifest = verify_archive(out_path, app_version=APP_VERSION)
        self.assertEqual(manifest.version, "1.0.1")

        before_bytes = out_path.read_bytes()
        with patch.object(host, "_choose_export_path", return_value=str(out_path)), \
             patch.object(host, "_confirm_overwrite", return_value=False):
            declined = host.user_action("c3", "export", project_id="share_demo")
        self.assertFalse(declined["ok"])
        self.assertEqual(declined["error_code"], "cancelled")
        self.assertEqual(out_path.read_bytes(), before_bytes)

        with patch.object(host, "_choose_export_path", return_value=""):
            cancelled = host.user_action("c3", "export", project_id="share_demo")
        self.assertEqual(cancelled["error_code"], "cancelled")

        with patch.object(host, "_choose_export_path", return_value=str(self.base / "bad.txt")):
            invalid = host.user_action("c3", "export", project_id="share_demo")
        self.assertEqual(invalid["error_code"], "invalid_destination")

        changed = self.write_file("share_demo", "extra.txt", "v3\n", "w2")
        self.assertTrue(changed["ok"], changed)
        out_two = self.base / "export" / "share_demo_v2.bsplugin"
        with patch.object(host, "_choose_export_path", return_value=str(out_two)):
            exported_two = host.user_action("c4", "export", project_id="share_demo")
        self.assertTrue(exported_two["ok"], exported_two)
        self.assertTrue(exported_two["bumped"])
        self.assertEqual(exported_two["declared_version"], "1.0.1")
        self.assertEqual(exported_two["version"], "1.0.2")
        self.assertIn("1.0.2", exported_two["message"])

        dialog_calls = []
        with patch.object(host, "_show_text_dialog", side_effect=lambda title, text: dialog_calls.append((title, text))):
            source = host.user_action("c5", "source", project_id="share_demo")
            diff = host.user_action("c5", "diff", project_id="share_demo")
        self.assertTrue(source["ok"], source)
        self.assertTrue(source["shown"])
        self.assertIn("plugin.json", source["files"])
        self.assertIn("share_demo", dialog_calls[0][0])
        self.assertIn("extra.txt", dialog_calls[0][1])
        self.assertTrue(diff["ok"], diff)
        self.assertTrue(diff["shown"])
        self.assertFalse(diff["identical"])
        self.assertTrue(diff["changes"])
        self.assertIn("plugin.json", [item["path"] for item in diff["changes"]])
        self.assertIn("1.0.2", dialog_calls[1][1])

        with patch.object(host, "_open_in_file_manager", return_value=True):
            folder = host.user_action("c5", "folder", project_id="share_demo")
            open_dir = host.user_action("c5", "open_dir", project_id="share_demo")
        self.assertTrue(folder["ok"], folder)
        self.assertTrue(folder["opened"])
        self.assertTrue(open_dir["ok"], open_dir)
        self.assertEqual(open_dir["action"], "open_dir")
        with patch.object(host, "_open_in_file_manager", return_value=False):
            folder_bad = host.user_action("c5", "folder", project_id="share_demo")
        self.assertEqual(folder_bad["error_code"], "gui_unavailable")

        unknown = host.user_action("c5", "install_plugin", project_id="share_demo")
        self.assertEqual(unknown["error_code"], "unknown_action")
        missing = host.user_action("c5", "install", project_id="missing_demo")
        self.assertEqual(missing["error_code"], "not_found")
        self.assertEqual(missing["action"], "install")
        self.assertEqual(missing["card_id"], "c5")
        self.assert_no_abs_path(unknown)
        self.assert_no_abs_path(missing)

    def test_install_while_trial_running_reports_trial_and_next_start_versions(self):
        self.make_project("live_install", files={
            "entry.py": simple_entry(marker="one"),
            "extra.txt": "v1\n",
        })
        manager = PluginManager(root=self.ext_root)
        self.addCleanup(manager.shutdown)
        manager.startup()
        session = FakeSession(manager)
        window = SimpleNamespace(plugin_session=session)
        host = ProjectHost(window)
        self.addCleanup(host.shutdown)

        loaded = host.handlers()["load_project"]({"project_id": "live_install", "request_id": "l1"})
        self.assertTrue(loaded["ok"], loaded)
        instance_before = manager.record("live_install").instance
        first_out = self.base / "live_v1.bsplugin"
        with patch.object(host, "_choose_export_path", return_value=str(first_out)):
            exported = host.user_action("card-live", "export", project_id="live_install")
        self.assertTrue(exported["ok"], exported)
        self.assertFalse(exported["bumped"])
        self.assertEqual(exported["version"], "1.0.0")
        changed = host.handlers()["write_project_file"]({
            "project_id": "live_install", "path": "extra.txt", "content": "v2\n",
            "baseline": self.store.digest("live_install", "extra.txt"),
            "request_id": "w1",
        })
        self.assertTrue(changed["ok"], changed)

        installed = host.user_action("card-live", "install", project_id="live_install")
        self.assertTrue(installed["ok"], installed)
        self.assertEqual(installed["kind"], "install")
        self.assertTrue(installed["bumped"])
        self.assertEqual(installed["declared_version"], "1.0.0")
        self.assertEqual(installed["version"], "1.0.1")
        self.assertEqual(installed["next_start_version"], "1.0.1")
        self.assertEqual(installed["trial_version"], "1.0.0")
        self.assertEqual(installed["trial_state"], "running")
        self.assertIn("1.0.0", installed["message"])
        self.assertIn("1.0.1", installed["message"])
        record = manager.record("live_install")
        self.assertIs(record.instance, instance_before)
        self.assertTrue(record.ready)
        self.assertEqual(host._trial_status("live_install").state, "running")
        self.assertEqual(host._trial_status("live_install").version, "1.0.0")
        registry = read_registry(self.ext_root)
        self.assertEqual(registry["plugins"]["live_install"]["desired"]["version"], "1.0.1")
        card = host.card_data("live_install")
        self.assertEqual(card["status"], "loaded")
        self.assertEqual(card["installed_version"], "1.0.1")
        self.assertEqual(card["version"], "1.0.1")
        self.assertEqual(card["trial_version"], "1.0.0")
        self.assertEqual(card["next_version"], "1.0.1")
        self.assert_no_abs_path(installed)


class PluginActionHandlerTests(HostBase):
    def test_list_describe_and_run_use_the_loaded_plugin_facade(self):
        self.session.actions = [
            {"action_id": "plugin:demo_plugin:integrate", "title": "积分"},
            {"action_id": "plugin:demo_plugin:sum", "title": "求和"},
        ]
        self.session.describe_map["plugin:demo_plugin:integrate"] = {
            "ok": True,
            "action": {"action_id": "plugin:demo_plugin:integrate", "title": "积分",
                       "parameters": [], "input_kinds": ["curve"], "output_kind": "curve"},
        }
        self.assertEqual(self.host.plugin_actions(),
                         ["plugin:demo_plugin:integrate", "plugin:demo_plugin:sum"])

        listed = self.host.plugin_handlers()["list_plugin_actions"]({})
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["count"], 2)
        self.assertEqual(self.session.run_calls, [])
        self.assertEqual(self.session.list_calls, 2)

        described = self.host.plugin_handlers()["describe_plugin_action"](
            {"action_id": "plugin:demo_plugin:integrate"}
        )
        self.assertTrue(described["ok"], described)
        self.assertEqual(described["action"]["action_id"], "plugin:demo_plugin:integrate")
        missing = self.host.plugin_handlers()["describe_plugin_action"](
            {"action_id": "plugin:demo_plugin:none"}
        )
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error_code"], "unknown_action")
        self.assertFalse(missing["executed"])
        self.assertEqual(missing["details"], {"action_id": "plugin:demo_plugin:none"})
        self.assertEqual(self.session.run_calls, [])

        ran = self.host.plugin_handlers()["run_plugin_action"]({
            "action_id": "plugin:demo_plugin:integrate",
            "source_id": "src1",
            "page_id": "page1",
            "params": {"scale": 2.0},
            "request_id": "run-1",
        })
        self.assertTrue(ran["ok"], ran)
        self.assertEqual(ran["binding"], {"source_id": "src1", "page_id": "page1"})
        self.assertEqual(ran["validation"], {"ok": True})
        self.assertEqual(ran["result"]["page_id"], "page_new")
        call = self.session.run_calls[0]
        self.assertEqual(call["action_id"], "plugin:demo_plugin:integrate")
        self.assertEqual(call["source_id"], "src1")
        self.assertEqual(call["page_id"], "page1")
        self.assertEqual(call["params"], {"scale": 2.0})
        self.assertFalse(call["trial"])
        self.assertEqual(call["request_id"], "run-1")

        self.session.run_result = {
            "ok": False,
            "status": "rejected",
            "code": "invalid_params",
            "message": "参数不合法 C:\\Users\\secret\\file.txt",
            "action_id": "plugin:demo_plugin:integrate",
            "request_id": "run-2",
            "details": {"param": "scale"},
        }
        rejected = self.host.run_plugin_action({
            "action_id": "plugin:demo_plugin:integrate",
            "source_id": "src1",
            "request_id": "run-2",
        })
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["code"], "invalid_params")
        self.assertEqual(rejected["error_code"], "invalid_params")
        self.assertNotIn("C:\\\\Users", json.dumps(rejected, ensure_ascii=False))

        self.window.plugin_session = SimpleNamespace(manager=self.manager)
        bare = ProjectHost(self.window)
        self.addCleanup(bare.shutdown)
        self.assertEqual(bare.plugin_actions(), [])
        unavailable = bare.plugin_handlers()["list_plugin_actions"]({})
        self.assertEqual(unavailable["error_code"], "plugin_host_unavailable")
        unavailable_run = bare.run_plugin_action({"action_id": "plugin:demo_plugin:sum"})
        self.assertEqual(unavailable_run["error_code"], "plugin_host_unavailable")


class RecentDescribeDirectoryTests(HostBase):
    def test_recent_describe_and_open_directory(self):
        self.make_project("older_app", name="较早", version="1.0.0")
        time.sleep(0.02)
        self.make_project("middle_app", name="中间", version="1.1.0")
        time.sleep(0.02)
        self.make_project("newest_app", name="最新", version="1.2.0",
                          files={"entry.py": "raise RuntimeError('must not import')\n"
                                             "from bandscope.extensions.api import Plugin as Base\n"
                                             "class Plugin(Base):\n"
                                             "    def create_panel(self, host):\n"
                                             "        return None\n"})
        recent = self.host.recent(2)
        self.assertEqual(len(recent), 2)
        self.assertEqual([item["project_id"] for item in recent], ["newest_app", "middle_app"])
        for item in recent:
            self.assertEqual(set(item), {"project_id", "name", "version", "modified",
                                         "installed_version", "complete"})
            self.assertIsInstance(item["modified"], float)
            self.assertEqual(item["installed_version"], "")
            self.assertIsInstance(item["complete"], bool)
            self.assert_no_abs_path(item)
        self.assertEqual(self.host.recent(0), [])
        self.assertEqual(len(self.host.recent(8)), 3)

        described = self.host.describe("newest_app")
        self.assertEqual(set(described), {"project_id", "name", "version", "description",
                                          "digest", "complete", "installed_version"})
        self.assertEqual(described["project_id"], "newest_app")
        self.assertEqual(described["name"], "最新")
        self.assertEqual(described["version"], "1.2.0")
        self.assertEqual(described["digest"], self.store.digest("newest_app"))
        self.assertTrue(described["complete"])
        self.assertIsNone(self.host.describe("missing_app"))
        self.assertIsNone(self.host.describe("bad id!"))

        opened = []
        with patch.object(self.host, "_open_in_file_manager",
                          side_effect=lambda path: opened.append(Path(path)) or True):
            result = self.host.open_directory()
        self.assertIsNone(result)
        self.assertEqual(opened, [self.projects_root])
        self.assertTrue(self.projects_root.is_dir())


class RealFacadeAndTrialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-projects-real-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "plugin-projects"
        self.ext_root = self.base / "extensions"
        self._env = project_root_env(self.projects_root)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)
        self.store = make_store(self.projects_root, self.ext_root)
        self.window, self.page = real_window_stubs()
        self.manager = PluginManager(root=self.ext_root)
        self.addCleanup(self.manager.shutdown)
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)
        self.window.plugin_session = self.session

    def test_real_loaded_plugin_facade_shapes_and_binding(self):
        host = ProjectHost(self.window)
        self.addCleanup(host.shutdown)
        signature = inspect.signature(PluginSession.run_action)
        for name in ("action_id", "source_id", "page_id", "params", "trial", "request_id"):
            self.assertIn(name, signature.parameters)
        self.assertEqual(host.plugin_actions(), [])
        listed = host.plugin_handlers()["list_plugin_actions"]({})
        self.assertTrue(listed["ok"], listed)
        self.assertEqual(listed["actions"], [])
        described = host.plugin_handlers()["describe_plugin_action"](
            {"action_id": "plugin:missing_plugin:run"}
        )
        self.assertFalse(described["ok"])
        self.assertTrue(described["error_code"])
        self.assertFalse(described["executed"])
        ran = host.run_plugin_action({
            "action_id": "plugin:missing_plugin:run",
            "source_id": "",
            "page_id": "",
            "params": {},
            "request_id": "real-run-1",
        })
        self.assertFalse(ran["ok"])
        self.assertEqual(ran["action_id"], "plugin:missing_plugin:run")
        self.assertEqual(ran["request_id"], "real-run-1")
        self.assertTrue(ran.get("code"))
        self.assertEqual(ran.get("error_code"), ran.get("code"))
        self.assertNotIn(str(self.base), json.dumps(ran, ensure_ascii=False))

    def test_real_facade_lists_describes_and_runs_loaded_api6_plugin(self):
        install_v6(self.ext_root, plugin_id="numeric_probe")
        self.manager.startup()
        self.session.mount_cards(self.page)
        record = self.manager.record("numeric_probe")
        self.assertTrue(record.ready, record.load_error)
        host = ProjectHost(self.window)
        self.addCleanup(host.shutdown)

        actions = host.plugin_actions()
        self.assertIn("plugin:numeric_probe:read_only_map", actions)
        self.assertIn("plugin:numeric_probe:shift_curve", actions)
        listed = host.plugin_handlers()["list_plugin_actions"]({})
        self.assertTrue(listed["ok"], listed)
        self.assertGreaterEqual(listed["count"], 1)
        by_id = {item["action_id"]: item for item in listed["actions"]}
        self.assertIn("plugin:numeric_probe:read_only_map", by_id)
        self.assertEqual(by_id["plugin:numeric_probe:read_only_map"]["plugin_id"], "numeric_probe")
        self.assertNotIn(str(self.base), json.dumps(listed, ensure_ascii=False))

        described = host.plugin_handlers()["describe_plugin_action"](
            {"action_id": "plugin:numeric_probe:shift_curve"}
        )
        self.assertTrue(described["ok"], described)
        action = described["action"]
        self.assertEqual(action["action_id"], "plugin:numeric_probe:shift_curve")
        self.assertEqual(action["input_kinds"], ["curve"])
        self.assertEqual(action["output_kind"], "curve")
        self.assertEqual(action["side_effect"], "creates_page")
        self.assertTrue(any(param["name"] == "offset" for param in action["parameters"]))

        ran = host.run_plugin_action({
            "action_id": "plugin:numeric_probe:read_only_map",
            "source_id": "",
            "page_id": "",
            "params": {},
            "request_id": "real-run-2",
        })
        self.assertFalse(ran["ok"])
        self.assertEqual(ran["action_id"], "plugin:numeric_probe:read_only_map")
        self.assertEqual(ran["request_id"], "real-run-2")
        self.assertFalse(ran["trial"])
        self.assertTrue(ran.get("code"))
        self.assertNotIn(str(self.base), json.dumps(ran, ensure_ascii=False))

    def test_open_reveals_trial_panel_and_reports_entry_points_without_panel(self):
        from PyQt5.QtWidgets import QApplication, QWidget
        from bandscope.ui.page_render_control import RenderControlPage

        page = RenderControlPage()
        page.resize(380, 320)
        page.show()
        self.addCleanup(page.close)
        self.window.page_render = page
        self.session.mount_cards(page)

        panel_entry = (
            "from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget\n"
            "from bandscope.extensions.api import Plugin as Base\n"
            "class DemoPanel(QWidget):\n"
            "    def __init__(self):\n"
            "        super().__init__()\n"
            "        self.label = QLabel('demo panel')\n"
            "        box = QVBoxLayout(self)\n"
            "        box.addWidget(self.label)\n"
            "class Plugin(Base):\n"
            "    def create_panel(self, host):\n"
            "        return DemoPanel()\n"
        )
        self.store.create("panel_demo", files={"entry.py": panel_entry}, version="1.0.0")
        host = ProjectHost(self.window)
        self.addCleanup(host.shutdown)

        loaded = host.handlers()["load_project"]({
            "project_id": "panel_demo", "request_id": "panel-load-1",
        })
        self.assertTrue(loaded["ok"], loaded)
        card = host._plugin_card_widget("panel_demo")
        self.assertIsNotNone(card)
        self.assertIsInstance(card, QWidget)
        card.hide()
        self.assertTrue(card.isHidden())
        opened = host.user_action("card-panel", "open", project_id="panel_demo")
        self.assertTrue(opened["ok"], opened)
        self.assertTrue(opened["opened"])
        self.assertIn("已打开插件面板", opened["message"])
        self.assertNotIn("no_panel", json.dumps(opened, ensure_ascii=False))
        QApplication.processEvents()
        self.assertFalse(card.isHidden())
        self.assertTrue(card.isVisible())
        self.assertEqual(opened["active_version"], "1.0.0")

        actions_entry = (
            "from bandscope.extensions.api import (\n"
            "    IntegrationAction, Plugin as Base, PluginAction,\n"
            ")\n"
            "class Plugin(Base):\n"
            "    def create_panel(self, host):\n"
            "        return None\n"
            "    def integration_actions(self):\n"
            "        return (IntegrationAction('demo_action', '演示动作'),)\n"
            "    def numeric_actions(self):\n"
            "        return (PluginAction(action_id='sum', inputs=('curve',), output='curve'),)\n"
        )
        manifest = {
            "id": "actions_demo", "name": "动作演示", "version": "1.0.0",
            "api_version": 3, "requires_app": APP_VERSION, "entry_point": "entry:Plugin",
            "capabilities": ["integration_action", "derived_result", "plugin_settings"],
        }
        self.store.create("actions_demo", manifest=manifest, files={"entry.py": actions_entry})
        loaded_actions = host.handlers()["load_project"]({
            "project_id": "actions_demo", "request_id": "actions-load-1",
        })
        self.assertTrue(loaded_actions["ok"], loaded_actions)
        self.assertIsNone(host._plugin_card_widget("actions_demo"))
        result = host.user_action("card-actions", "open", project_id="actions_demo")
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["opened"])
        self.assertNotEqual(result.get("error_code"), "no_panel")
        self.assertNotIn("no_panel", json.dumps(result, ensure_ascii=False))
        self.assertTrue(result["entry_points"])
        kinds = {item["kind"] for item in result["entry_points"]}
        self.assertIn("integration_action", kinds)
        self.assertIn("numeric_action", kinds)
        self.assertIn("plugin_settings", kinds)
        ids = {item.get("action_id") for item in result["entry_points"]}
        self.assertIn("actions_demo:demo_action", ids)
        self.assertIn("plugin:actions_demo:sum", ids)
        self.assertIn("演示动作", result["message"])
        self.assertTrue(any("视图右键" in item["where"] for item in result["entry_points"]))

        self.store.create("plain_open_demo", files={"entry.py": simple_entry()})
        loaded_plain = host.handlers()["load_project"]({
            "project_id": "plain_open_demo", "request_id": "plain-load-1",
        })
        self.assertTrue(loaded_plain["ok"], loaded_plain)
        bare = host.user_action("card-plain", "open", project_id="plain_open_demo")
        self.assertEqual(bare["error_code"], "no_panel")
        self.assertEqual(bare["entry_points"], [])

    def test_end_trial_restores_installed_version_and_keeps_source(self):
        plugin_id = "restore_demo"
        archive = make_plugin_archive(
            self.base / "installed.bsplugin",
            manifest=manifest_payload(plugin_id, version="1.0.0"),
            entry_source=simple_entry(marker="installed"),
        )
        install_synthetic(archive, root=self.ext_root, app_version=APP_VERSION)
        self.manager.startup()
        self.session.mount_cards(self.page)
        record = self.manager.record(plugin_id)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.origin, "installed")
        registry_path = self.ext_root / "registry.json"
        registry_before = registry_path.read_bytes()

        self.store.create(
            plugin_id,
            version="1.1.0",
            name="恢复演示",
            files={"entry.py": simple_entry(marker="trial")},
        )
        host = ProjectHost(self.window)
        self.addCleanup(host.shutdown)
        loaded = host.handlers()["load_project"]({"project_id": plugin_id, "request_id": "l1"})
        self.assertTrue(loaded["ok"], loaded)
        self.assertEqual(loaded["status"], "loaded")
        self.assertEqual(loaded["version"], "1.1.0")
        self.assertTrue(loaded["trial"]["replaced_installed"])
        self.assertEqual(host._trial_status(plugin_id).state, "running")
        self.assertEqual(host._trial_status(plugin_id).version, "1.1.0")
        self.assertEqual(registry_path.read_bytes(), registry_before)
        card = host.card_data(plugin_id)
        self.assertEqual(card["status"], "loaded")
        self.assertEqual(card["installed_version"], "1.0.0")
        self.assertTrue(card["can_update"])

        ended = host.user_action("card-real", "end_trial", project_id=plugin_id)
        self.assertTrue(ended["ok"], ended)
        self.assertEqual(ended["trial_state"], "ended")
        self.assertTrue(ended["source_preserved"])
        self.assertTrue(ended["message"])
        self.assertEqual(host._trial_status(plugin_id).state, "idle")
        record_after = self.manager.record(plugin_id)
        self.assertIsNotNone(record_after)
        self.assertEqual(record_after.origin, "installed")
        self.assertTrue(record_after.ready, record_after.load_error)
        running_version = str(
            getattr(record_after, "running_version", "")
            or getattr(record_after.manifest, "version", "")
        )
        self.assertEqual(running_version, "1.0.0")
        self.assertEqual(registry_path.read_bytes(), registry_before)
        self.assertEqual(self.store.get(plugin_id).version, "1.1.0")
        after = host.card_data(plugin_id)
        self.assertEqual(after["status"], "not_loaded")
        self.assertEqual(after["installed_version"], "1.0.0")


class RestrictedSyntheticTestTests(HostBase):
    @unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
    def test_real_restricted_process_runs_declared_synthetic_tests(self):
        self.make_project("restricted_demo", files=selftest_files())
        verdict = valid_verdict(self.base / "verdict.json")
        with verdict_environment(verdict):
            receipt = self.call("test_project", {"project_id": "restricted_demo", "request_id": "r1"})
        if receipt.get("error_code") == "isolation_unavailable" or receipt.get("status") == "not_run":
            self.skipTest("restricted process unavailable: " + str(receipt.get("reason", "")))
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["samples"][0]["ok"], True)
        self.assertEqual(receipt["digest"], self.store.digest("restricted_demo"))

    @unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
    def test_real_restricted_selftest_cancel_terminates_wait(self):
        files = selftest_files(entry="def run(inputs, params):\n    while True:\n        pass\n")
        declaration = json.loads(files["tests/selftest.json"])
        declaration["timeout"] = 30
        files["tests/selftest.json"] = json.dumps(declaration)
        self.make_project("cancel_restricted", files=files)
        verdict = valid_verdict(self.base / "verdict.json")
        token = CancelToken()
        with verdict_environment(verdict):
            early, plan = self.host.prepare_test_project({"project_id": "cancel_restricted"})
            if early is not None and early.get("error_code") == "isolation_unavailable":
                self.skipTest("restricted process unavailable: " + str(early.get("reason", "")))
            self.assertIsNone(early)
            outcome = {}

            def work():
                outcome["value"] = self.host.run_test_project_cases(plan, cancel_token=token)

            thread = threading.Thread(target=work, daemon=True)
            begin = time.monotonic()
            thread.start()
            time.sleep(1.0)
            token.cancel()
            thread.join(8.0)
            elapsed = time.monotonic() - begin
            alive = thread.is_alive()
        if alive:
            thread.join(2.0)
        self.assertFalse(alive)
        self.assertLess(elapsed, 10.0)
        result = outcome["value"]
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["samples"][0]["error_code"], "cancelled")
        receipt = self.host.finish_test_project(plan, result)
        self.assertEqual(receipt["error_code"], "cancelled")


if __name__ == "__main__":
    unittest.main()
