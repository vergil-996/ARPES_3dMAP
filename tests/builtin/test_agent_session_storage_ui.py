"""Offline coverage for session persistence feedback in the Agent composer."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PyQt5 import QtCore, QtWidgets
from PyQt5.QtTest import QTest

from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.runtime import AgentRuntime


class SessionStorageDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        ctx = SimpleNamespace(
            data_dir=Path(self.enterContext(TemporaryDirectory())), settings_store=lambda: None,
            contributions=lambda _: (), get_service=lambda key, required=False: None,
            publish=lambda *args, **kwargs: None,
        )
        self.runtime = AgentRuntime(ctx, provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.runtime.close)
        self.dialog = AgentDialog(self.runtime)
        self.addCleanup(self._close_dialog)
        self.dialog.show()
        self.app.processEvents()

    def _close_dialog(self):
        self.dialog.close()
        self.dialog.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)

    def test_retry_saves_only_the_current_session_and_never_replays_a_turn(self):
        dlg = self.dialog
        ctrl = dlg.controller
        session = ctrl.session
        dlg.input.setPlainText("未发送的草稿")
        session.save_warning = "未能保存"
        dlg._tick()
        self.assertTrue(dlg.save_warning.isVisible())
        self.assertTrue(dlg.save_retry_button.isVisible())
        self.assertEqual(dlg.save_retry_button.text(), "重试保存")

        def fail(item):
            item.save_warning = "仍未保存，请检查写入权限"
            raise PermissionError("synthetic")

        store = self.runtime.sessions_store
        with (patch.object(store, "save", side_effect=fail) as save,
              patch.object(ctrl, "send") as send, patch.object(ctrl, "resume") as resume,
              patch.object(ctrl, "_dispatch_call") as dispatch):
            QTest.mouseClick(dlg.save_retry_button, QtCore.Qt.LeftButton)
            save.assert_called_once_with(session)
            self.assertEqual(dlg.save_warning.text(), "仍未保存，请检查写入权限")
            self.assertTrue(dlg.save_retry_button.isVisible())

            def backup(item):
                item.save_warning = ""
                item.storage_notice = "此会话已保存在备用目录"

            save.side_effect = backup
            QTest.mouseClick(dlg.save_retry_button, QtCore.Qt.LeftButton)
            self.assertEqual(save.call_count, 2)
            self.assertIs(save.call_args.args[0], session)
            self.assertFalse(dlg.save_warning.isVisible())
            self.assertFalse(dlg.save_retry_button.isVisible())
            self.assertTrue(dlg.storage_notice.isVisible())
            self.assertEqual(dlg.storage_notice.text(), session.storage_notice)
            dlg._retry_session_save()
            self.assertEqual(save.call_count, 2)
            send.assert_not_called()
            resume.assert_not_called()
            dispatch.assert_not_called()
            self.assertEqual(dlg.input.toPlainText(), "未发送的草稿")

    def test_notice_refresh_and_switch_do_not_leak_state_between_sessions(self):
        dlg = self.dialog
        first = dlg.new_session(title="会话甲")
        second = dlg.new_session(title="会话乙")
        first.save_warning = "会话甲保存失败"
        second.storage_notice = "会话乙使用备用目录"
        dlg._tick()
        self.assertEqual(dlg.storage_notice.text(), second.storage_notice)
        self.assertFalse(dlg.save_retry_button.isVisible())
        self.assertTrue(dlg._select_session(first.id))
        self.assertTrue(dlg.save_retry_button.isVisible())
        self.assertEqual(dlg.save_warning.text(), first.save_warning)
        self.assertFalse(dlg.storage_notice.isVisible())
        self.assertTrue(dlg._select_session(second.id))
        self.assertFalse(dlg.save_warning.isVisible())
        self.assertFalse(dlg.save_retry_button.isVisible())
        self.assertTrue(dlg.storage_notice.isVisible())
        second.storage_notice = ""
        dlg._tick()
        self.assertFalse(dlg.storage_notice.isVisible())
        self.assertEqual(dlg.storage_notice.text(), "")

    def test_retry_updates_the_saved_session_and_sidebar_without_sending(self):
        dlg = self.dialog
        session = dlg.new_session(title="保存前")
        session.title = "仅在内存中的标题"
        session.save_warning = "尚未保存"
        dlg.refresh_all()
        store = self.runtime.sessions_store
        with patch.object(store, "save", wraps=store.save) as save:
            QTest.mouseClick(dlg.save_retry_button, QtCore.Qt.LeftButton)
            dlg._tick()
            save.assert_called_once_with(session)
        restored = store.load(session.id)
        self.assertEqual(restored.title, session.title)
        self.assertEqual(restored.entries, [])
        self.assertFalse(dlg.save_warning.isVisible())
        self.assertFalse(dlg.save_retry_button.isVisible())
        self.assertIn(session.title, dlg.session_list.currentItem().text())

    def test_startup_warning_refreshes_and_can_retry_before_first_save(self):
        dlg = self.dialog
        store = self.runtime.sessions_store
        session = dlg.controller.session
        self.assertFalse(session.saved)
        with patch.object(store, "startup_warning", "默认目录暂不可写"):
            dlg._tick()
            self.assertEqual(dlg.save_warning.text(), store.startup_warning)
            self.assertTrue(dlg.save_retry_button.isVisible())
            self.assertTrue(dlg.save_folder_button.isVisible())
            self.assertEqual(dlg.save_folder_button.text(), "另选目录…")
            store.startup_warning = "新的预警"
            dlg._tick()
            self.assertEqual(dlg.save_warning.text(), "新的预警")
            with patch.object(store, "save", wraps=store.save) as save:
                QTest.mouseClick(dlg.save_retry_button, QtCore.Qt.LeftButton)
                save.assert_called_once_with(session)
            self.assertTrue(session.saved)
            self.assertFalse(dlg.save_folder_button.isVisible())
            self.assertFalse(dlg.save_retry_button.isVisible())
            self.assertFalse(dlg.save_warning.isVisible())

    def test_folder_choice_handles_cancellation_error_and_success_without_replay(self):
        dlg = self.dialog
        store = self.runtime.sessions_store
        ctrl = dlg.controller
        session = ctrl.session
        folder = self.enterContext(TemporaryDirectory())
        dlg.input.setPlainText("尚未发送的内容")
        session.save_warning = "当前会话尚未保存"

        def fail(item, path):
            item.save_warning = "所选目录也无法写入"
            raise PermissionError("synthetic")

        def succeed(item, path):
            item.saved = True
            item.save_warning = ""
            item.storage_notice = "本次运行已改存到备用位置"

        with (patch.object(store, "startup_warning", "启动预警"),
              patch.object(store, "save_in_recovery_folder", side_effect=fail) as recover,
              patch.object(QtWidgets.QFileDialog, "getExistingDirectory", side_effect=["", folder, folder]) as pick,
              patch.object(store, "save") as ordinary_save, patch.object(ctrl, "send") as send,
              patch.object(ctrl, "resume") as resume, patch.object(ctrl, "_dispatch_call") as dispatch):
            dlg._tick()
            self.assertEqual(dlg.save_warning.text(), "当前会话尚未保存")
            QTest.mouseClick(dlg.save_folder_button, QtCore.Qt.LeftButton)
            pick.assert_called_once_with(dlg, "请选择个人可写目录以保存当前及后续新会话")
            recover.assert_not_called()
            self.assertEqual(session.save_warning, "当前会话尚未保存")
            QTest.mouseClick(dlg.save_folder_button, QtCore.Qt.LeftButton)
            recover.assert_called_once_with(session, folder)
            self.assertEqual(dlg.save_warning.text(), "所选目录也无法写入")
            self.assertTrue(dlg.save_folder_button.isVisible())
            recover.side_effect = succeed
            QTest.mouseClick(dlg.save_folder_button, QtCore.Qt.LeftButton)
            self.assertEqual(recover.call_count, 2)
            self.assertTrue(dlg.storage_notice.isVisible())
            self.assertEqual(dlg.storage_notice.text(), session.storage_notice)
            self.assertFalse(dlg.save_warning.isVisible())
            self.assertFalse(dlg.save_retry_button.isVisible())
            self.assertFalse(dlg.save_folder_button.isVisible())
            self.assertEqual(dlg.input.toPlainText(), "尚未发送的内容")
            ordinary_save.assert_not_called()
            send.assert_not_called()
            resume.assert_not_called()
            dispatch.assert_not_called()

    def test_saved_session_cannot_fork_even_if_warning_text_is_unchanged(self):
        dlg = self.dialog
        store = self.runtime.sessions_store
        session = dlg.controller.session
        session.save_warning = "无法写入"
        dlg._tick()
        self.assertTrue(dlg.save_folder_button.isVisible())
        store.save(session)
        session.save_warning = "无法写入"
        dlg._tick()
        self.assertTrue(dlg.save_retry_button.isVisible())
        self.assertFalse(dlg.save_folder_button.isVisible())
        with patch.object(QtWidgets.QFileDialog, "getExistingDirectory") as pick:
            dlg._retry_session_save(choose_folder=True)
            pick.assert_not_called()

    def test_folder_choice_is_discarded_if_saved_or_switched_while_chooser_is_open(self):
        dlg = self.dialog
        store = self.runtime.sessions_store
        folder = self.enterContext(TemporaryDirectory())

        def save_while_choosing(*args):
            store.save(dlg.controller.session)
            return folder

        def switch_while_choosing(*args):
            target = self.runtime.create_session("另一会话", activate=False, persist=False)
            dlg._select_session(target.id)
            return folder

        with patch.object(store, "save_in_recovery_folder") as recover:
            for callback in (save_while_choosing, switch_while_choosing):
                with self.subTest(callback=callback.__name__), patch.object(
                        QtWidgets.QFileDialog, "getExistingDirectory", side_effect=callback) as pick:
                    store.startup_warning = "无法写入"
                    session = self.runtime.create_session("未保存会话", activate=False, persist=False)
                    self.assertTrue(dlg._select_session(session.id))
                    self.assertTrue(dlg.save_folder_button.isVisible())
                    QTest.mouseClick(dlg.save_folder_button, QtCore.Qt.LeftButton)
                    pick.assert_called_once()
                    recover.assert_not_called()
                    if callback is switch_while_choosing:
                        self.assertIsNot(dlg.controller.session, session)
                        self.assertFalse(dlg.controller.session.saved)
                    else:
                        self.assertTrue(session.saved)

    def test_chosen_folder_receives_current_and_future_sessions_only(self):
        dlg = self.dialog
        store = self.runtime.sessions_store
        folder = Path(self.enterContext(TemporaryDirectory()))
        old = dlg.new_session(title="已保存会话")
        current = dlg.new_session(title="未保存会话", persist=False)
        store.startup_warning = "原位置不可用"
        dlg._tick()
        with patch.object(QtWidgets.QFileDialog, "getExistingDirectory", return_value=str(folder)):
            QTest.mouseClick(dlg.save_folder_button, QtCore.Qt.LeftButton)
        target = folder / "BandScope-Recovery" / "plugin-data" / "builtin.agent" / "sessions"
        self.assertTrue((target / f"{current.id}.json").is_file())
        self.assertTrue(dlg.storage_notice.isVisible())
        self.assertFalse(dlg.save_folder_button.isVisible())
        self.assertFalse(dlg.save_retry_button.isVisible())
        following = dlg.new_session(title="后续会话")
        self.assertTrue((target / f"{following.id}.json").is_file())
        self.assertTrue(dlg.storage_notice.isVisible())
        self.assertTrue(dlg._select_session(old.id))
        self.assertFalse(dlg.storage_notice.isVisible())
        self.assertFalse((target / f"{old.id}.json").exists())
        self.assertTrue((store.root / f"{old.id}.json").is_file())
