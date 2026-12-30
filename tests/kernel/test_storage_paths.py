"""Storage routing, bootstrap choices and administrative access."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bandscope.contracts.errors import NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.core import i18n
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.storage_location import Locations
from bandscope.kernel.storage_paths import StoragePaths
from bandscope.kernel import storage_startup


class _Probe(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx
        if ctx.plugin_id == "builtin.agent":
            self.skills = ctx.get_service("kernel.storage_paths").path("skills")


class StoragePathTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.install = self.root / "程序 安装"
        self.install.mkdir()
        self.exe = self.install / "BandScope.exe"
        environ = patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "local")})
        environ.start()
        self.addCleanup(environ.stop)

    def test_first_install_is_per_executable_and_repeat_start_preserves_selection(self):
        with patch.object(storage_startup, "_choice", side_effect=AssertionError("unexpected prompt")):
            paths = storage_startup.installed_paths(self.exe)
            self.addCleanup(paths.account.close)
            self.assertEqual(paths.data, self.install / "UserData")
            self.assertEqual(paths.cache, self.install / "Cache")
            self.assertEqual(Path(paths.path("updates")), paths.cache / "updates")
            self.assertEqual(Path(paths.path("skills")), paths.data / "agent/skills")
            paths.account.close()
            other = self.root / "reinstalled" / "BandScope_NVIDIA.exe"
            second = storage_startup.installed_paths(other)
            self.addCleanup(second.account.close)
            self.assertEqual(second.data, paths.data)
            self.assertEqual(second.cache, paths.cache)
            self.assertFalse(other.parent.exists())

    def test_upgrade_move_survives_initial_cache_selection(self):
        settings = self.root / "local/BandScope/settings"
        settings.mkdir(parents=True)
        (settings / "builtin.shell.json").write_text("{}")
        with patch.object(storage_startup, "_choice", side_effect=["move"]), \
                patch.object(storage_startup, "_run_progress", side_effect=lambda _, work: work(None)):
            paths = storage_startup.installed_paths(self.exe)
            self.addCleanup(paths.account.close)
            self.assertEqual(paths.data, self.install / "UserData")
            self.assertEqual(paths.cache, self.install / "Cache")
            self.assertEqual((paths.data / "settings/builtin.shell.json").read_text(), "{}")
            self.assertTrue(paths.account.config["verifying"])
            self.assertEqual(paths.account.confirm()["status"], "verified")
            self.assertTrue((settings / "builtin.shell.json").is_file())

    def test_first_start_later_only_prompts_once(self):
        settings = self.root / "local/BandScope/settings"
        settings.mkdir(parents=True)
        (settings / "builtin.shell.json").write_text("{}")
        with patch.object(storage_startup, "_choice", return_value="later") as ask, \
                patch.object(storage_startup, "_run_progress", side_effect=lambda _, work: work(None)):
            paths = storage_startup.installed_paths(self.exe)
            self.addCleanup(paths.account.close)
            self.assertTrue(paths.account.config["later"])
            self.assertEqual(paths.data, settings.parent)
            paths.account.close()
            again = storage_startup.installed_paths(self.exe)
            self.addCleanup(again.account.close)
            self.assertEqual(again.data, paths.data)
            ask.assert_called_once()

    def test_missing_root_exit_does_not_create_new_root(self):
        paths = storage_startup.installed_paths(self.exe)
        self.addCleanup(paths.account.close)
        record = paths.account.file.read_bytes()
        paths.account.close()
        paths.data.rename(self.root / "offline")
        with patch.object(storage_startup, "_choice", return_value="exit") as ask:
            self.assertIsNone(storage_startup.installed_paths(self.exe))
            ask.assert_called_once()
        self.assertFalse(paths.data.exists())
        self.assertEqual(record, paths.account.file.read_bytes())

    def test_recovery_prompt_translates_before_plugin_activation_and_keeps_path(self):
        from PyQt5.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or QApplication([])
        self.addCleanup(i18n.set_language, i18n.language_preference())
        literal = str(self.root / "存储管理_{v1}" / "取消")
        account = SimpleNamespace(config={"data": {"path": literal}})
        observed = []

        def capture(box):
            observed.append((box.windowTitle(), box.text(), box.defaultButton().text()))
            return QMessageBox.Cancel

        with patch.object(QMessageBox, "exec_", capture):
            for code, heading, warning, retry in (
                ("de", "Datenordner wiederherstellen", "nicht gelöscht", "Erneut prüfen"),
                ("en", "Recover user data folder", "will not be erased", "Check again"),
                ("zh", "恢复用户数据目录", "原有数据不会被清除", "重新检测"),
            ):
                with self.subTest(code=code):
                    i18n.set_language(code)
                    self.assertFalse(storage_startup._recover(account, "目标磁盘不可用。"))
                    title, message, button = observed[-1]
                    self.assertEqual(title, heading)
                    self.assertIn(warning, message)
                    self.assertIn(literal, message)
                    self.assertIn(i18n.tr("目标磁盘不可用。"), message)
                    self.assertEqual(button, retry)
        app.processEvents()

    def test_blocked_cache_verification_suspends_only_cache(self):
        paths = storage_startup.installed_paths(self.exe)
        self.addCleanup(paths.account.close)
        with patch("bandscope.kernel.storage_location.probe_write", side_effect=PermissionError("cache")):
            with self.assertRaises(PermissionError):
                paths.account.verify("cache")
        self.assertEqual(paths.path("derived"), str(paths.data / "derived"))
        with self.assertRaises(OSError):
            paths.allocate_temp("mat")
        self.assertFalse((paths.cache / "tmp").exists())
        paths.account.verify("cache")
        self.assertEqual(paths.path("tmp"), str(paths.cache / "tmp"))

    def test_nonempty_install_data_does_not_block_keep_legacy(self):
        legacy = self.root / "local/BandScope"
        (legacy / "derived").mkdir(parents=True)
        (legacy / "derived/old.npz").write_bytes(b"keep")
        occupied = self.install / "UserData"
        occupied.mkdir()
        (occupied / "unknown").write_bytes(b"other")
        with patch.object(storage_startup, "_choice", side_effect=["keep"]), \
                patch.object(storage_startup, "_run_progress", side_effect=lambda _, work: work(None)):
            paths = storage_startup.installed_paths(self.exe)
            self.addCleanup(paths.account.close)
            self.assertEqual(paths.data, legacy)
            self.assertFalse((occupied / ".bandscope-root.json").exists())
            self.assertEqual((occupied / "unknown").read_bytes(), b"other")

    def test_first_profile_is_not_inferred_from_legacy_only_or_empty_directories(self):
        loc = Locations(self.install)
        for name in ("settings", "agent/sessions", "plugins/installed", "extensions", "projects"):
            (loc.legacy / name).mkdir(parents=True)
        (loc.legacy / "agent/sessions/old.json").write_text("{}")
        (loc.legacy / "extensions/registry.json").write_text("{}")
        (loc.legacy / "settings/builtin.updates.json").write_text('{"updates/last_check_utc":"yesterday"}')
        self.assertEqual(loc.candidates(), [])
        (loc.legacy / "agent/skills/example").mkdir(parents=True)
        (loc.legacy / "agent/skills/example/SKILL.md").write_text("keep")
        self.assertEqual(loc.candidates(), [loc.legacy])

    def test_replaced_volume_and_unsafe_locations(self):
        loc = Locations(self.install)
        loc.select("data", loc.default("data"))
        loc.select("cache", loc.default("cache"))
        for forbidden in (self.install, self.install / "_internal", self.install / "Cache",
                          loc.state, loc.default("data") / "other", self.root):
            with self.assertRaises(ValueError):
                loc.validate(forbidden, "data")
        old = loc.default("data").rename(self.root / "original")
        new = loc.default("data")
        new.mkdir()
        (new / ".bandscope-root.json").write_bytes((old / ".bandscope-root.json").read_bytes())
        with self.assertRaises(ValueError):
            loc.verify()
        self.assertEqual(len(list(new.iterdir())), 1)

    def test_storage_admin_requires_live_manual_bundled_shell(self):
        rt = KernelRuntime(data_root=self.root / "data")
        self.addCleanup(rt.shutdown)
        rt._register_kernel_services()
        shell, agent, foreign = [
            rt.activate_plugin_object(_Probe(), plugin_id=pid)
            for pid in ("builtin.shell", "builtin.agent", "outside")
        ]
        self.assertEqual(Path(agent.plugin.skills), rt.data_root / "agent/skills")
        admin = shell.context.get_service("kernel.storage_admin")
        self.assertEqual(admin.locations()["data"], str(rt.data_root))
        for other in (foreign, agent):
            with self.assertRaises(NotAuthorizedError):
                other.context.get_service("kernel.storage_admin").scan()
        with self.assertRaises(NotAuthorizedError):
            agent.context.get_service("kernel.storage_paths").path("receipts")
        for channel in ("internal", "external"):
            with rt.action_access.invocation(channel), self.assertRaises(NotAuthorizedError):
                admin.scan()
        shell.deactivate()
        with self.assertRaises(StalePluginInstanceError):
            admin.locations()

    def test_isolation_paths_are_not_shared(self):
        a, b = (StoragePaths(self.root / n) for n in ("a", "b"))
        for key in ("tmp", "logs", "skills", "catalog", "receipts", "updates", "derived"):
            self.assertTrue(Path(a.path(key)).is_relative_to(a.data))
            self.assertNotEqual(a.path(key), b.path(key))
        self.assertFalse((self.root / "local").exists())
