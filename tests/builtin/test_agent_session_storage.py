"""Storage failure and recovery with isolated directories, no profile access."""
import errno
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bandscope.builtin.agent import sessions
from bandscope.builtin.agent.sessions import Session, SessionStore, describe_save_failure


class SessionStorageTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.primary = self.base / "sessions"
        self.sibling = self.base / "sessions-recovery"
        self.pick = self.base / "private"
        self.pick.mkdir()
        self.alternate = self.pick / "BandScope-Recovery" / "plugin-data" / "builtin.agent" / "sessions"

    def test_probe_checks_replacement_and_cleans_only_its_files(self):
        self.primary.mkdir()
        unrelated = self.primary / "external.tmp"
        unrelated.write_bytes(b"keep")
        SessionStore.probe(self.primary)
        with patch.object(sessions.os, "replace", side_effect=PermissionError("private path")):
            store = SessionStore(self.primary, check_storage=True)
        self.assertIn("拒绝", store.startup_warning)
        self.assertNotIn("private path", store.startup_warning)
        self.assertEqual(list(self.primary.iterdir()), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b"keep")
        self.assertEqual(list(self.sibling.iterdir()), [])
        item = Session()
        store.save(item)
        self.assertFalse(store.startup_warning)
        self.assertFalse(item.storage_notice)
        self.assertTrue((self.primary / (item.id + ".json")).is_file())

    def test_auto_recovery_pins_each_history_across_restart_and_delete(self):
        old = Session(title="已有会话")
        SessionStore(self.primary).save(old)
        real_probe = SessionStore.probe

        def blocked(path):
            if path == self.primary:
                raise PermissionError(errno.EACCES, "write denied", "private")
            real_probe(path)

        with patch.object(SessionStore, "probe", side_effect=blocked):
            store = SessionStore(self.primary, check_storage=True)
        self.assertFalse(store.startup_warning)
        new = Session(title="备用会话")
        store.save(new)
        self.assertIn("备用", new.storage_notice)
        self.assertNotIn(str(self.base), json.dumps(new.to_dict()))
        self.assertTrue((self.sibling / (new.id + ".json")).exists())
        self.assertFalse((self.primary / (new.id + ".json")).exists())
        store.save(store.load(old.id))
        self.assertFalse((self.sibling / (old.id + ".json")).exists())
        again = SessionStore(self.primary, check_storage=True)
        self.assertEqual({s.id for s in again.list()}, {old.id, new.id})
        self.assertEqual([row["title"] for row in again.disk_summaries({old.id})], [new.title])
        restored = again.load(new.id)
        self.assertIn("备用", restored.storage_notice)
        restored.title = "保留历史"
        again.save(restored)
        self.assertEqual(SessionStore(self.sibling).load(new.id).title, restored.title)
        self.assertEqual([s.id for s in again.search("保留")], [new.id])
        again.delete(new.id)
        self.assertFalse(list(self.sibling.iterdir()))
        self.assertEqual([s.id for s in again.list()], [old.id])

    def test_saved_conversation_never_forks_or_loses_a_readable_version(self):
        store = SessionStore(self.primary, check_storage=True)
        item = Session(title="上次保存")
        store.save(item)
        item.title = "尚未保存"
        with patch.object(sessions.os, "replace", side_effect=PermissionError("private path")):
            with self.assertRaises(PermissionError):
                store.save(item)
        self.assertNotIn("private path", item.save_warning)
        self.assertIn("未保存", item.save_warning)
        with self.assertRaises(ValueError):
            store.save_in_recovery_folder(item, self.pick)
        self.assertFalse(self.alternate.exists())
        self.assertFalse(self.sibling.exists())
        self.assertEqual(store.load(item.id).title, "上次保存")
        self.assertFalse(list(self.primary.glob("*.tmp")))
        store.save(item)
        self.assertFalse(item.save_warning)
        self.assertEqual(store.load(item.id).title, item.title)

    def test_bad_destination_does_not_redirect_future_saves_or_replace_another_session(self):
        store = SessionStore(self.primary, check_storage=True)
        item = Session()
        with patch.object(SessionStore, "probe", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                store.save_in_recovery_folder(item, self.pick)
        self.assertIn("空间", item.save_warning)
        self.assertFalse(item.saved)
        self.alternate.mkdir(parents=True)
        other = self.alternate / (item.id + ".json")
        other.write_bytes(b"unrelated")
        with self.assertRaises(FileExistsError):
            store.save_in_recovery_folder(item, self.pick)
        self.assertEqual(other.read_bytes(), b"unrelated")
        store.save(item)
        self.assertFalse(item.storage_notice)
        self.assertTrue((self.primary / other.name).is_file())

    def test_inaccessible_primary_does_not_hide_new_or_previously_recovered_sessions(self):
        store = SessionStore(self.primary)
        new = Session()
        store.save_in_recovery_folder(new, self.pick)
        later = Session()
        store.save(later)
        scan = sessions.os.scandir

        def denied(root):
            if root == self.primary:
                raise PermissionError("no read")
            return scan(root)

        with patch.object(sessions.os, "scandir", side_effect=denied):
            self.assertEqual({s.id for s in store.list()}, {new.id, later.id})
            self.assertEqual(len(store.disk_summaries(())), 2)
        self.assertEqual({s.id for s in SessionStore(self.alternate).list()}, {new.id, later.id})
        self.assertFalse(self.primary.exists())

    def test_errors_distinguish_causes_and_never_include_exception_text(self):
        locked = PermissionError("secret")
        locked.winerror = 32
        for exc, fragment in (
            (PermissionError("secret"), "拒绝"), (locked, "占用"),
            (OSError(errno.ENOSPC, "secret"), "空间"), (TypeError("secret"), "格式"),
            (sessions.SessionTooLargeError("secret"), "上限"), (RuntimeError("secret"), "保存失败"),
        ):
            with self.subTest(exc=exc):
                self.assertIn(fragment, describe_save_failure(exc))
                self.assertNotIn("secret", describe_save_failure(exc))

    def test_size_limit_uses_encoded_size_and_removes_only_archived_cache(self):
        store = SessionStore(self.primary)
        item = Session(title="多字节标题")
        store.save(item)
        path = self.primary / (item.id + ".json")
        snapshot = path.read_bytes()
        item.recipient_contexts = {"a" * 32: {"messages": [{"role": "user", "content": "历史"}]}}
        with patch.object(sessions, "_MAX_FILE", len(snapshot)):
            store.save(item)
            self.assertEqual(path.read_bytes(), snapshot)
            self.assertTrue(item.recipient_contexts)
            item.title += "数"
            with self.assertRaises(sessions.SessionTooLargeError):
                store.save(item)
            self.assertIn("上限", item.save_warning)
            self.assertEqual(path.read_bytes(), snapshot)
            self.assertFalse(list(self.primary.glob("*.tmp")))
