# -*- coding: utf-8 -*-
"""窗口内试用：加载/重载/恢复/结束、失败回退、安装版临时替换与登记表隔离。"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QLabel, QWidget

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions import packaging
from bandscope.extensions.api import PluginRecord
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager, forget_plugin_modules
from bandscope.extensions.projects import ProjectError, ProjectStore
from bandscope.extensions.trial import TrialManager
from tests.support.plugins import (
    install_synthetic,
    make_plugin_archive,
    manifest_payload,
    read_registry,
)

PLUGIN_ID = "trial_demo"


def plugin_entry(log_path):
    lines = [
        "from pathlib import Path",
        "",
        "from PyQt5.QtWidgets import QLabel",
        "",
        "from bandscope.extensions.api import Plugin as Base",
        "from .version import TEXT, FAIL",
        f"LOG = Path(r'{Path(log_path).as_posix()}')",
        "",
        "",
        "class Plugin(Base):",
        "    def create_panel(self, host):",
        "        if FAIL:",
        "            raise RuntimeError('panel boom')",
        "        self.panel = QLabel(TEXT)",
        "        return self.panel",
        "",
        "    def release(self):",
        "        with open(LOG, 'a', encoding='utf-8') as handle:",
        "            handle.write('release;')",
        "",
    ]
    return "\n".join(lines)


def version_source(text="one", fail=False):
    return f"TEXT = {text!r}\nFAIL = {bool(fail)!r}\n"


class _PageStub:
    def __init__(self):
        self.mounted = {}
        self.removed = []
        self.visible = {}

    def mount_extension_card(self, plugin_id, title, panel):
        self.mounted[plugin_id] = (title, panel)
        return QWidget()

    def remove_extension_card(self, plugin_id):
        self.removed.append(plugin_id)
        self.mounted.pop(plugin_id, None)

    def set_extension_card_visible(self, plugin_id, visible, *, animate=True):
        self.visible[plugin_id] = bool(visible)


class _SettingsStub:
    def __init__(self):
        self._values = {}

    def value(self, key, default="", type=None):
        return self._values.get(key, default)

    def setValue(self, key, value):
        self._values[key] = value


def make_window():
    page = _PageStub()
    window = SimpleNamespace(
        page_render=page,
        request_refresh=lambda *args, **kwargs: None,
        toast_manager=None,
        settings=_SettingsStub(),
    )
    return window, page


class TrialTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "plugin-projects"
        self.extensions_root = self.base / "extensions"
        self.store = ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )
        self.log = self.base / "release.log"
        self.window, self.page = make_window()
        # 安装版入口模块名按插件 id 固定；在 manager/session 收尾之后清掉，避免
        # 同一测试进程里不同用例的 .version 相对导入互相污染。
        self.addCleanup(forget_plugin_modules, PLUGIN_ID)
        self.manager = PluginManager(root=self.extensions_root)
        self.addCleanup(self.manager.shutdown)
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)
        self.trial = TrialManager(self.session, self.store)

    def make_project(self, plugin_id=PLUGIN_ID, *, text="one", fail=False):
        return self.store.create(
            plugin_id,
            files={
                "entry.py": plugin_entry(self.log),
                "version.py": version_source(text, fail),
            },
        )

    def write_version(self, plugin_id, *, text, fail=False):
        self.store.write(
            plugin_id,
            "version.py",
            version_source(text, fail),
            baseline=self.store.digest(plugin_id, "version.py"),
        )

    def releases(self):
        if not self.log.is_file():
            return 0
        return self.log.read_text(encoding="utf-8").count("release")

    def panel_text(self, plugin_id=PLUGIN_ID):
        mounted = self.page.mounted.get(plugin_id)
        self.assertIsNotNone(mounted, self.page.mounted)
        panel = mounted[1]
        self.assertIsInstance(panel, QLabel)
        return panel.text()

    def install_plugin(self, *, text="installed", version="1.0.0"):
        archive = make_plugin_archive(
            self.base / "staging" / "installed.bsplugin",
            manifest=manifest_payload(PLUGIN_ID, version=version),
            entry_source=plugin_entry(self.log),
            files={"version.py": version_source(text, False)},
        )
        install_synthetic(archive, root=self.extensions_root, app_version=APP_VERSION)
        self.manager.startup()
        self.session.mount_cards(self.page)
        record = self.manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        return record


class TrialBasicsTests(TrialTestCase):
    def test_load_reload_and_end_keep_registry_empty_and_release_once(self):
        info = self.make_project()
        registry_path = self.extensions_root / "registry.json"

        result = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(result.state, "loaded", result.message)
        self.assertEqual(result.version, "1.0.0")
        self.assertIn("已热加载", result.message)
        self.assertEqual(self.panel_text(), "one")
        record = self.manager.record(PLUGIN_ID)
        self.assertEqual(record.origin, "sandbox")
        self.assertTrue(record.ready)
        status = self.trial.status(PLUGIN_ID)
        self.assertEqual(status.state, "running")
        self.assertTrue(status.active)
        self.assertEqual(status.version, "1.0.0")
        self.assertEqual(status.digest, result.digest)
        self.assertFalse(registry_path.exists())

        # 同一 ID 同时只挂一个实例：重复 load 被拒绝。
        second = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(second.state, "rejected")
        self.assertIn("重载", second.message)
        self.assertEqual(len([r for r in self.manager.plugins() if r.plugin_id == PLUGIN_ID]), 1)

        old_instance = self.manager.record(PLUGIN_ID).instance
        self.write_version(PLUGIN_ID, text="two")
        declined = self.trial.reload(PLUGIN_ID, confirm=lambda revision: False)
        self.assertEqual(declined.state, "rejected")
        self.assertIs(self.manager.record(PLUGIN_ID).instance, old_instance)
        self.assertEqual(self.panel_text(), "one")
        self.assertEqual(self.releases(), 0)

        reloaded = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(reloaded.state, "reloaded", reloaded.message)
        self.assertNotEqual(reloaded.digest, result.digest)
        self.assertEqual(self.panel_text(), "two")
        self.assertEqual(self.releases(), 1)
        self.assertIsNot(self.manager.record(PLUGIN_ID).instance, old_instance)
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "running")

        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "ended", ended.message)
        self.assertIsNone(self.manager.record(PLUGIN_ID))
        self.assertNotIn(PLUGIN_ID, self.page.mounted)
        self.assertEqual(self.releases(), 2)
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")
        self.assertFalse(registry_path.exists())
        # 结束试用不会删除制作目录里的源码。
        self.assertTrue((info.path / "entry.py").is_file())
        self.assertTrue((info.path / "version.py").is_file())

    def test_check_failure_blocks_loading_and_can_be_fixed(self):
        self.store.create(
            PLUGIN_ID,
            files={
                "entry.py": "def broken(:\n",
                "README.md": "# broken\n",
            },
        )
        failed = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(failed.state, "failed")
        self.assertTrue(failed.retryable)
        self.assertIn("检查未通过", failed.message)
        self.assertIsNone(self.manager.record(PLUGIN_ID))
        self.assertNotIn(PLUGIN_ID, self.page.mounted)
        status = self.trial.status(PLUGIN_ID)
        self.assertEqual(status.state, "not_running")
        self.assertTrue(status.retryable)

        self.store.write(
            PLUGIN_ID,
            "entry.py",
            plugin_entry(self.log),
            baseline=self.store.digest(PLUGIN_ID, "entry.py"),
        )
        self.store.write(
            PLUGIN_ID,
            "version.py",
            version_source("fixed"),
            baseline="",
        )
        loaded = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(loaded.state, "loaded", loaded.message)
        self.assertEqual(self.panel_text(), "fixed")

    def test_confirm_decline_and_digest_change_do_not_touch_instances(self):
        self.make_project()
        declined = self.trial.load(PLUGIN_ID, confirm=lambda revision: False)
        self.assertEqual(declined.state, "rejected")
        self.assertIn("未确认", declined.message)
        self.assertIsNone(self.manager.record(PLUGIN_ID))
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")

        def mutate_during_confirm(revision):
            self.write_version(PLUGIN_ID, text="changed-during-confirm")
            return True

        changed = self.trial.load(PLUGIN_ID, confirm=mutate_during_confirm)
        self.assertEqual(changed.state, "failed")
        self.assertIn("已变化", changed.message)
        self.assertIsNone(self.manager.record(PLUGIN_ID))
        self.assertNotIn(PLUGIN_ID, self.page.mounted)

    def test_shutdown_ends_trials_and_restart_never_autoloads(self):
        self.make_project()
        self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "running")

        self.trial.shutdown()
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")
        self.assertTrue(self.trial.load(PLUGIN_ID, confirm=lambda revision: True).state == "rejected")

        # 新窗口 / 重启：目录里有源码不会自动运行或自动占用 ID。
        window2, page2 = make_window()
        manager2 = PluginManager(root=self.extensions_root)
        self.addCleanup(manager2.shutdown)
        session2 = PluginSession(window2, manager=manager2)
        self.addCleanup(session2.shutdown)
        trial2 = TrialManager(session2, self.store)
        self.assertEqual(trial2.status(PLUGIN_ID).state, "idle")
        self.assertIsNone(manager2.record(PLUGIN_ID))
        self.assertNotIn(PLUGIN_ID, page2.mounted)

    def test_reload_failure_falls_back_to_previous_content(self):
        self.make_project(text="one")
        first = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(first.state, "loaded")
        old_instance = self.manager.record(PLUGIN_ID).instance

        # 预检失败不触碰正在运行的实例。
        self.store.write(
            PLUGIN_ID,
            "entry.py",
            "def broken(:\n",
            baseline=self.store.digest(PLUGIN_ID, "entry.py"),
        )
        preflight = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(preflight.state, "failed")
        self.assertIs(self.manager.record(PLUGIN_ID).instance, old_instance)
        self.assertEqual(self.panel_text(), "one")
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "running")

        # 恢复 entry，构造一个通过静态检查但面板构造失败的新版本。
        self.store.write(
            PLUGIN_ID,
            "entry.py",
            plugin_entry(self.log),
            baseline=self.store.digest(PLUGIN_ID, "entry.py"),
        )
        self.write_version(PLUGIN_ID, text="bad", fail=True)
        broken = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(broken.state, "rolled_back", broken.message)
        self.assertTrue(broken.restored_previous)
        self.assertEqual(broken.version, "1.0.0")
        self.assertIn("恢复上一版", broken.message)
        self.assertEqual(self.panel_text(), "one")
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "running")
        self.assertEqual(self.trial.status(PLUGIN_ID).version, "1.0.0")
        self.assertIsNot(self.manager.record(PLUGIN_ID).instance, old_instance)
        # 旧实例与构造/挂载失败的新候选各释放一次。
        self.assertEqual(self.releases(), 2)
        self.assertNotIn(PLUGIN_ID, self.session.errors())

    def test_restore_failure_reports_not_running_and_allows_retry(self):
        self.make_project(text="one")
        self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.write_version(PLUGIN_ID, text="bad", fail=True)
        original_instantiate = self.trial._instantiate_copy

        # 让回滚构造上一版时抛出 _LoadError。
        from bandscope.extensions.trial import _LoadError

        def instantiate_with_broken_restore(copy):
            if copy.files.get("version.py") == version_source("one").encode("utf-8"):
                raise _LoadError("restore boom")
            return original_instantiate(copy)

        with mock.patch.object(
            self.trial, "_instantiate_copy", side_effect=instantiate_with_broken_restore
        ):
            failed = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(failed.state, "failed")
        self.assertTrue(failed.retryable)
        self.assertFalse(failed.restored_previous)
        self.assertIn("restore boom", failed.message)
        self.assertIn("未运行", failed.message)
        status = self.trial.status(PLUGIN_ID)
        self.assertEqual(status.state, "not_running")
        self.assertTrue(status.retryable)
        self.assertEqual(self.session.plugin_lifecycle(PLUGIN_ID)[0], "not_running")
        self.assertNotIn(PLUGIN_ID, self.page.mounted)

        # 重试：恢复上一版成功。
        retried = self.trial.restore_previous(PLUGIN_ID)
        self.assertEqual(retried.state, "restored", retried.message)
        self.assertEqual(self.panel_text(), "one")
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "running")


class InstalledPluginTrialTests(TrialTestCase):
    def test_installed_plugin_is_temporarily_replaced_and_restored(self):
        installed_record = self.install_plugin(text="installed")
        self.assertEqual(self.panel_text(), "installed")
        installed_instance = installed_record.instance
        registry_path = self.extensions_root / "registry.json"
        registry_before = registry_path.read_bytes()
        content_dir = self.manager.root / installed_record.path
        content_before = {p.relative_to(content_dir).as_posix(): p.read_bytes()
                          for p in content_dir.rglob("*") if p.is_file()}

        self.make_project(text="project")
        loaded = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(loaded.state, "loaded", loaded.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertEqual(record.origin, "installed")
        self.assertEqual(record.version, "1.0.0")
        self.assertTrue(record.ready)
        self.assertIsNot(record.instance, installed_instance)
        self.assertEqual(self.panel_text(), "project")
        self.assertEqual(registry_path.read_bytes(), registry_before)
        self.assertNotEqual(set(content_before), set())
        content_after = {p.relative_to(content_dir).as_posix(): p.read_bytes()
                         for p in content_dir.rglob("*") if p.is_file()}
        self.assertEqual(content_after, content_before)
        status = self.trial.status(PLUGIN_ID)
        self.assertEqual(status.state, "running")
        self.assertTrue(status.replaced_installed)

        self.write_version(PLUGIN_ID, text="project-two")
        reloaded = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(reloaded.state, "reloaded", reloaded.message)
        self.assertEqual(self.panel_text(), "project-two")
        self.assertEqual(registry_path.read_bytes(), registry_before)

        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "ended", ended.message)
        self.assertIn("安装版", ended.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.manifest.version, "1.0.0")
        self.assertEqual(record.running_version, "1.0.0")
        self.assertEqual(record.digest, installed_record.digest)
        self.assertEqual(self.panel_text(), "installed")
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")
        self.assertEqual(registry_path.read_bytes(), registry_before)
        # 安装内容没有被改写，也没有写健康/回滚记录。
        content_final = {p.relative_to(content_dir).as_posix(): p.read_bytes()
                         for p in content_dir.rglob("*") if p.is_file()}
        self.assertEqual(content_final, content_before)
        registry = read_registry(self.extensions_root)
        self.assertIsNone(registry["plugins"][PLUGIN_ID].get("failed"))

    def test_failed_first_load_on_installed_restores_installed_version(self):
        installed_record = self.install_plugin(text="installed")
        installed_instance = installed_record.instance
        registry_before = (self.extensions_root / "registry.json").read_bytes()
        self.make_project(text="broken", fail=True)

        failed = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(failed.state, "failed", failed.message)
        self.assertTrue(failed.retryable)
        self.assertTrue(failed.restored_previous)
        self.assertIn("安装版", failed.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertIsNot(record.instance, installed_instance)
        self.assertEqual(record.manifest.version, "1.0.0")
        self.assertEqual(self.panel_text(), "installed")
        self.assertEqual((self.extensions_root / "registry.json").read_bytes(), registry_before)
        status = self.trial.status(PLUGIN_ID)
        self.assertEqual(status.state, "not_running")
        self.assertTrue(status.retryable)

        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "ended")
        self.assertTrue(self.manager.record(PLUGIN_ID).ready)
        self.assertEqual(self.panel_text(), "installed")
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")

    def test_installed_health_records_and_registry_survive_reload_failure(self):
        self.install_plugin(text="installed")
        registry_path = self.extensions_root / "registry.json"
        registry_before = registry_path.read_bytes()
        self.make_project(text="one")
        self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.write_version(PLUGIN_ID, text="bad", fail=True)
        result = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(result.state, "rolled_back", result.message)
        self.assertEqual(self.panel_text(), "one")
        self.assertEqual(registry_path.read_bytes(), registry_before)
        self.trial.end(PLUGIN_ID)
        self.assertEqual(registry_path.read_bytes(), registry_before)


class TrialTimeoutTests(TrialTestCase):
    def test_blocked_old_task_times_out_and_restore_works_after_task_exits(self):
        self.make_project(text="one")
        self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        started, gate = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def work(snapshot, params, cancel):
            started.set()
            gate.wait(5)

        runner = self.session._analysis_runner
        token = self.session.instance_token(PLUGIN_ID)
        runner.submit(
            PLUGIN_ID,
            SimpleNamespace(page_id="p", snapshot_id="s", plugin_id=PLUGIN_ID),
            work,
            owner=token,
        )
        self.assertTrue(started.wait(3))
        self.write_version(PLUGIN_ID, text="two")
        late = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True, timeout_ms=0)
        self.assertIn(late.state, ("timeout", "failed", "rolled_back"), late.message)
        self.assertTrue(late.retryable)

        gate.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and runner.pending_count() != 0:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertEqual(runner.pending_count(), 0)
        # 等宿主收尾完成后重试恢复上一版 / 重新加载。
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.app.processEvents()
            self.session.poll_replacements()
            if self.session.plugin_lifecycle(PLUGIN_ID)[0] not in ("replacing", "exiting"):
                break
            time.sleep(0.005)
        retried = self.trial.restore_previous(PLUGIN_ID)
        if retried.state not in ("restored", "rolled_back"):
            retried = self.trial.reload(PLUGIN_ID, confirm=lambda revision: True)
        self.assertIn(retried.state, ("restored", "reloaded", "loaded"), retried.message)
        self.assertEqual(self.panel_text(), "one")


class DialogTrialIntegrationTests(TrialTestCase):
    def test_dialog_import_then_offer_trial_runs_without_model_config(self):
        import json
        import bandscope.extensions.plugin_dialog as plugin_dialog_module
        from bandscope.extensions.plugin_dialog import PluginManagerPanel

        dialog_id = "dialog_trial_demo"
        source = self.base / "external_dialog"
        source.mkdir(parents=True)
        (source / "plugin.json").write_text(
            json.dumps(manifest_payload(dialog_id), ensure_ascii=False), encoding="utf-8"
        )
        (source / "entry.py").write_text(plugin_entry(self.log), encoding="utf-8")
        (source / "version.py").write_text(version_source("dialog"), encoding="utf-8")

        messages = []
        self.window.messages = messages
        self.window._show_message = lambda title, text, icon=None: messages.append((title, text))
        panel = PluginManagerPanel(self.window, self.session, project_store=self.store)
        self.addCleanup(panel.shutdown)
        self.assertEqual(
            [panel.tabs.tabText(index) for index in range(panel.tabs.count())],
            ["已安装", "官方插件"],
        )

        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(source),
        ), mock.patch.object(panel, "offer_imported_project", return_value="trial"), mock.patch.object(
            panel, "confirm_project_trial", return_value=True
        ):
            panel.btn_import_folder.click()

        info = self.store.get(dialog_id)
        self.assertEqual(panel.last_imported_project.plugin_id, dialog_id)
        self.assertEqual(self.panel_text(dialog_id), "dialog")
        record = self.manager.record(dialog_id)
        self.assertEqual(record.origin, "sandbox")
        self.assertTrue(record.ready)
        self.assertTrue(any("已热加载" in title for title, _text in messages), messages)
        self.assertIsNotNone(panel._owned_trial_manager)
        ended = panel._owned_trial_manager.end(dialog_id)
        self.assertEqual(ended.state, "ended", ended.message)
        self.assertTrue((info.path / "entry.py").is_file())


class InstallDuringTrialTests(TrialTestCase):
    def test_install_during_trial_then_end_restores_installed_version_in_window(self):
        info = self.make_project(text="trial-installed")
        loaded = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(loaded.state, "loaded", loaded.message)
        trial_instance = self.manager.record(PLUGIN_ID).instance
        self.assertEqual(self.panel_text(), "trial-installed")

        installed = packaging.install_project(info.path, manager=self.manager, store=self.store)
        self.assertEqual(installed.version, "1.0.0")
        self.assertFalse(installed.bumped)
        record = self.manager.record(PLUGIN_ID)
        self.assertEqual(record.origin, "installed")
        self.assertTrue(record.ready)
        self.assertIs(record.instance, trial_instance)
        self.assertEqual(record.version, "1.0.0")
        self.assertEqual(record.source.get("kind"), "local")
        self.assertEqual(self.panel_text(), "trial-installed")
        registry_before = (self.extensions_root / "registry.json").read_bytes()

        # 安装后继续改源码；结束试用应恢复安装时确认的安装版，而不是当前源码。
        self.write_version(PLUGIN_ID, text="edited-after-install")
        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "ended", ended.message)
        self.assertIn("安装版", ended.message)
        self.assertIn("1.0.0", ended.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record.origin, "installed")
        self.assertTrue(record.ready, record.load_error)
        self.assertIsNot(record.instance, trial_instance)
        self.assertEqual(self.panel_text(), "trial-installed")
        self.assertEqual((self.extensions_root / "registry.json").read_bytes(), registry_before)
        self.assertEqual(
            self.store.read(PLUGIN_ID, "version.py"),
            version_source("edited-after-install"),
        )
        self.assertTrue((info.path / "entry.py").is_file())
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")

    def test_install_update_during_installed_trial_restores_new_installed_version(self):
        installed_record = self.install_plugin(text="installed-one")
        self.assertEqual(installed_record.version, "1.0.0")
        self.assertEqual(self.panel_text(), "installed-one")

        info = self.make_project(text="project-installed")
        loaded = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(loaded.state, "loaded", loaded.message)
        self.assertEqual(self.panel_text(), "project-installed")

        updated = packaging.install_project(info.path, manager=self.manager, store=self.store)
        self.assertTrue(updated.bumped)
        self.assertEqual(updated.version, "1.0.1")
        self.assertEqual(updated.previous_version, "1.0.0")
        record = self.manager.record(PLUGIN_ID)
        self.assertEqual(record.origin, "installed")
        self.assertEqual(record.version, "1.0.1")
        self.assertEqual(record.running_version, "1.0.0")
        self.assertEqual(self.panel_text(), "project-installed")
        registry_before = (self.extensions_root / "registry.json").read_bytes()

        self.write_version(PLUGIN_ID, text="project-edited-after-install")
        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "ended", ended.message)
        self.assertIn("1.0.1", ended.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.manifest.version, "1.0.1")
        self.assertEqual(record.running_version, "1.0.1")
        self.assertEqual(self.panel_text(), "project-installed")
        self.assertEqual((self.extensions_root / "registry.json").read_bytes(), registry_before)
        self.assertEqual(
            self.store.read(PLUGIN_ID, "version.py"),
            version_source("project-edited-after-install"),
        )

    def test_end_reports_not_running_and_retries_after_installed_content_missing(self):
        info = self.make_project(text="trial-live")
        self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        trial_instance = self.manager.record(PLUGIN_ID).instance
        packaging.install_project(info.path, manager=self.manager, store=self.store)
        record = self.manager.record(PLUGIN_ID)
        content_dir = self.manager.root / record.path
        shutil.rmtree(content_dir)

        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "failed", ended.message)
        self.assertTrue(ended.retryable)
        self.assertIn("恢复安装版失败", ended.message)
        self.assertIn("不存在", ended.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertIsNotNone(record)
        self.assertEqual(record.origin, "installed")
        self.assertFalse(record.ready)
        self.assertIsNone(record.instance)
        self.assertNotIn(PLUGIN_ID, self.page.mounted)
        status = self.trial.status(PLUGIN_ID)
        self.assertEqual(status.state, "not_running")
        self.assertTrue(status.retryable)
        self.assertIsNot(trial_instance, record.instance)

        # 修复安装内容（重新走安装事务）后可重试结束试用并恢复安装版。
        packaging.install_project(info.path, manager=self.manager, store=self.store)
        retried = self.trial.end(PLUGIN_ID)
        self.assertEqual(retried.state, "ended", retried.message)
        record = self.manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.origin, "installed")
        self.assertEqual(self.panel_text(), "trial-live")
        self.assertEqual(self.trial.status(PLUGIN_ID).state, "idle")


class DialogInstallDuringTrialTests(TrialTestCase):
    def test_dialog_lists_installed_plugin_during_trial_with_source_actions(self):
        from PyQt5.QtWidgets import QPushButton
        import bandscope.extensions.plugin_dialog as plugin_dialog_module
        from bandscope.extensions.plugin_dialog import PluginManagerPanel

        info = self.make_project(text="dialog-live")
        loaded = self.trial.load(PLUGIN_ID, confirm=lambda revision: True)
        self.assertEqual(loaded.state, "loaded", loaded.message)
        trial_instance = self.manager.record(PLUGIN_ID).instance
        packaging.install_project(info.path, manager=self.manager, store=self.store)

        messages = []
        self.window.messages = messages
        self.window._show_message = lambda title, text, icon=None: messages.append((title, text))
        panel = PluginManagerPanel(
            self.window, self.session, project_store=self.store, trial_manager=self.trial
        )
        self.addCleanup(panel.shutdown)
        row = panel._row_for_plugin(PLUGIN_ID)
        self.assertGreaterEqual(row, 0, "安装后的插件应立即出现在已安装列表")
        self.assertIn("Agent 制作", panel.table.item(row, 0).text())
        container = panel.table.cellWidget(row, plugin_dialog_module.ACTIONS_COLUMN)
        buttons = {button.property("action"): button for button in container.findChildren(QPushButton)}
        self.assertEqual(set(buttons), {"open_location", "open_source", "continue_authoring"})
        self.assertEqual(buttons["open_source"].toolTip(), str(info.path))
        record = self.manager.record(PLUGIN_ID)
        self.assertEqual(record.origin, "installed")
        self.assertIs(record.instance, trial_instance)
        self.assertTrue(record.ready)
        self.assertEqual(self.panel_text(), "dialog-live")

        captured = []
        panel.continue_authoring_requested.connect(captured.append)
        buttons["continue_authoring"].click()
        self.assertEqual(captured, [PLUGIN_ID])

        ended = self.trial.end(PLUGIN_ID)
        self.assertEqual(ended.state, "ended", ended.message)
        panel.refresh()
        row = panel._row_for_plugin(PLUGIN_ID)
        self.assertGreaterEqual(row, 0)
        self.assertIn("Agent 制作", panel.table.item(row, 0).text())
        self.assertEqual(self.panel_text(), "dialog-live")


if __name__ == "__main__":
    unittest.main()
