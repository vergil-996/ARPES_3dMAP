"""Exercise the vendor picker and request routing using isolated, in-memory profiles."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PyQt5 import QtCore, QtTest, QtWidgets

from bandscope.builtin.agent import credentials, provider_catalog
from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.deepseek import build_request_body, stream
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.settings import AgentSettingsPage
from bandscope.kernel.lifecycle import KernelRuntime


class ProviderPickerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        records = {}
        self.enterContext(patch.multiple(
            credentials, _api=object,
            _read=lambda _api, target: records.get(target),
            _write=lambda _api, target, data: records.__setitem__(target, data),
            _delete=lambda _api, target: records.pop(target, None),
        ))
        self.store = credentials.ProviderStore(prefix="isolated-provider-ui")
        self.cfg = AgentConfig(store=self.store)
        with patch("bandscope.builtin.agent.settings.AgentConfig", return_value=self.cfg):
            self.page = AgentSettingsPage()
        self.addCleanup(self.page.deleteLater)
        self.page.refresh_providers()

    def choose(self, preset_id):
        combo = self.page.provider_combo
        index = combo.findData(preset_id)
        self.assertGreaterEqual(index, 0)
        combo.setCurrentIndex(index)

    def test_search_filters_names_aliases_and_domains_and_commits_only_a_real_choice(self):
        page = self.page
        page.show()
        self.addCleanup(page.close)
        self.app.processEvents()
        combo = page.provider_combo
        editor = combo.lineEdit()
        search = combo.completer()
        popup = search.popup()
        page.key_edit.setText("synthetic")
        QtTest.QTest.mouseClick(editor, QtCore.Qt.LeftButton)
        self.app.processEvents()
        self.assertTrue(popup.isVisible())
        self.assertEqual(search.completionCount(), combo.count())
        QtTest.QTest.keyClicks(popup, "KiMi")
        self.app.processEvents()
        self.assertEqual(popup.model().index(0, 0).data(), "月之暗面")
        self.assertEqual(combo.currentData(), "deepseek")
        page.save_provider()
        self.assertIsNone(self.cfg.current())
        QtTest.QTest.keyClick(popup, QtCore.Qt.Key_Return)
        self.assertEqual(combo.currentData(), "moonshotai-cn")
        self.assertEqual(page.key_edit.text(), "")
        combo.showPopup()
        QtTest.QTest.keyClicks(popup, "gLm")
        self.app.processEvents()
        first = popup.model().index(0, 0)
        self.assertEqual(first.data(), "智谱")
        QtTest.QTest.mouseClick(popup.viewport(), QtCore.Qt.LeftButton, pos=popup.visualRect(first).center())
        self.assertEqual(combo.currentData(), "zhipuai")
        editor.selectAll()
        QtTest.QTest.keyClicks(editor, "no-match-93842")
        self.assertFalse(search.completionCount())
        self.assertIn("未找到", page.provider_status.text())
        QtTest.QTest.keyClick(editor, QtCore.Qt.Key_Escape)
        self.assertEqual(combo.currentText(), "智谱")
        for term, expected in (("暗面", "月之暗面"), ("deepseek.com", "DeepSeek"),
                               ("LaUdE", "Anthropic"), ("custom", "自定义供应商")):
            search.setCompletionPrefix(term)
            self.assertEqual(search.completionModel().index(0, 0).data(), expected)
        page.cap_toggle.setChecked(True)
        suggestions = page.model_edit.completer()
        suggestions.setCompletionPrefix("Lm-")
        self.assertGreater(suggestions.completionCount(), 0)
        self.assertTrue(all("lm-" in suggestions.completionModel().index(i, 0).data().lower()
                            for i in range(suggestions.completionCount())))

    def test_abandoning_a_new_key_keeps_saved_accounts_model_list(self):
        page = self.page
        page.key_edit.setText("account-one")
        page.save_provider()
        pid = self.cfg.active_id
        before = list(self.cfg.models[pid])
        page.key_edit.setText("account-two")
        page._apply_models(pid, ["private-second-model"])
        self.assertEqual(self.cfg.models[pid], before)
        page.refresh_providers()
        self.assertEqual(self.cfg.settings().key, "account-one")
        self.assertEqual(page.model_combo.findText("private-second-model"), -1)

    def test_dialog_completion_keeps_the_account_when_model_names_overlap(self):
        for digit in ("1", "2"):
            provider = credentials.Provider(digit * 16, "Account " + digit, "https://example.org/v1",
                                            "shared-flash", "synthetic-" + digit)
            self.store.save(provider, active=provider.id)
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = KernelRuntime(data_root=folder)
        self.addCleanup(runtime.shutdown)
        self.assertTrue(runtime.boot().ok)
        agent = runtime.active_instance("builtin.agent").plugin.runtime
        agent.set_provider_store(self.store)
        cfg = agent.config
        cfg.model_fetcher = Mock(return_value=[])
        cfg.reload()
        for saved in cfg.providers:
            cfg.set_models(saved.id, ["shared-flash", "shared-pro"])
        dialog = AgentDialog(agent)
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.app.processEvents()
        editor = dialog.model.lineEdit()
        editor.setFocus()
        editor.selectAll()
        QtTest.QTest.keyClicks(editor, "PrO")
        self.app.processEvents()
        popup = editor.completer().popup()
        self.assertEqual(popup.model().rowCount(), 1)
        first = popup.model().index(0, 0)
        QtTest.QTest.mouseClick(popup.viewport(), QtCore.Qt.LeftButton, pos=popup.visualRect(first).center())
        dialog.input.setFocus()
        self.app.processEvents()
        self.assertEqual(cfg.settings().model, "shared-pro")
        self.assertEqual(cfg.settings().key, "synthetic-2")
        self.assertEqual(cfg.active_id, "2" * 16)
        cfg.model_fetcher.assert_not_called()

    def test_six_quick_setups_use_their_own_wire_protocol_and_survive_reload(self):
        page = self.page
        self.assertEqual([page.provider_combo.itemText(i) for i in range(6)],
                         ["DeepSeek", "月之暗面", "智谱", "MiniMax", "OpenAI", "Anthropic"])
        expected = [
            ("deepseek", "/chat/completions", "messages"),
            ("moonshotai-cn", "/v1/chat/completions", "messages"),
            ("zhipuai", "/api/paas/v4/chat/completions", "messages"),
            ("minimax-cn", "/anthropic/v1/messages", "messages"),
            ("openai", "/v1/responses", "input"),
            ("anthropic", "/v1/messages", "messages"),
        ]
        for i, (pid, path, field) in enumerate(expected):
            with self.subTest(provider=pid):
                self.choose(pid)
                self.assertTrue(all(w.isHidden() for w in
                                    (page.name_edit, page.endpoint_edit, page.protocol_combo, page.model_row)))
                self.assertEqual(page.key_edit.text(), "")
                self.assertEqual(page.key_edit.echoMode(), QtWidgets.QLineEdit.Password)
                page.key_edit.setText(f"synthetic-{i}")
                page.save_provider()
                self.assertEqual(page.provider_list.count(), i + 1, page.provider_status.text())
                self.assertEqual(page.key_edit.text(), "")
                page.use_provider()
                cfg = AgentConfig(store=self.store)
                cfg.reload()
                profile = cfg.active()
                self.assertEqual(profile.preset_id, pid)
                self.assertEqual(profile.key, f"synthetic-{i}")
                self.assertEqual(profile.model, provider_catalog.get_preset(pid).models[0])
                self.assertIn(profile.model, cfg.models[profile.id])
                settings = cfg.settings()
                self.assertEqual(ChatController._recipient_key_for(None, settings), cfg.recipient_key())
                payload = build_request_body(settings, [{"role": "user", "content": "ping"}], 512)
                with patch("http.client.HTTPSConnection") as connect:
                    # Stop at dispatch. No real provider or usage is involved.
                    connect.return_value.request.side_effect = OSError("test stop")
                    with self.assertRaises(OSError):
                        stream(settings, payload, 5)
                    sent = connect.return_value.request.call_args.args
                self.assertEqual(sent[:2], ("POST", path))
                self.assertIn(field, json.loads(sent[2]))
                if pid in ("minimax-cn", "anthropic"):
                    self.assertEqual(sent[3]["x-api-key"], profile.key)
                else:
                    self.assertEqual(sent[3]["Authorization"], "Bearer " + profile.key)

    def test_custom_and_protocol_change_never_reuse_remote_credentials_or_old_results(self):
        page = self.page
        page.key_edit.setText("draft")
        self.choose("")
        self.assertTrue(all(not w.isHidden() for w in
                            (page.name_edit, page.endpoint_edit, page.protocol_combo, page.model_row)))
        self.assertEqual(page.key_edit.text(), "")
        page.key_edit.setText("custom")
        page.save_provider()
        self.assertEqual(self.cfg.providers, [])
        page.endpoint_edit.setText("https://example.org/Prefix/v1")
        self.assertEqual(page.key_edit.text(), "")
        page.protocol_combo.setCurrentIndex(page.protocol_combo.findData("openai-responses"))
        page.name_edit.setText("Custom")
        page.model_edit.setText("private-model")
        page.key_edit.setText("synthetic-key")
        page.save_provider()
        self.assertEqual(self.cfg.settings().api, "openai-responses")
        self.assertEqual(self.cfg.settings().endpoint, "https://example.org/Prefix/v1")
        pid, _, _, canon = page._resolve_fetch_target()
        page._active_fetch_seqs[f"{pid}|{canon}"] = 7
        page.protocol_combo.setCurrentIndex(page.protocol_combo.findData("anthropic-messages"))
        page._apply_models_scoped(7, pid, canon, ["stale"])
        self.assertNotIn(pid, self.cfg.models)
        self.assertEqual(page._resolve_fetch_target()[1], "")
        page.save_provider()
        self.assertIn("密钥", page.provider_status.text())
        self.assertEqual(self.cfg.settings().api, "openai-responses")
        page.key_edit.setText("another")
        page.save_provider()
        self.assertEqual(self.cfg.settings().api, "anthropic-messages")
        page.delete_provider()
        self.assertIsNone(self.cfg.current())
        self.assertEqual(page.provider_combo.currentData(), "deepseek")
        self.assertFalse(page.key_edit.text())

    def test_model_selection_and_catalog_refresh_keep_the_draft(self):
        page = self.page
        self.choose("openai")
        page.cap_toggle.setChecked(True)
        self.assertFalse(page.model_row.isHidden())
        self.assertTrue(page.cap_output_field.isHidden())
        self.assertIn("models.dev", page.cap_summary_label.text())
        self.assertGreater(page.model_combo.count(), 1)
        page.model_combo.setCurrentIndex(1)
        model = page.model_edit.text()
        page.key_edit.setText("synthetic-key")
        for success in (True, False):
            with patch.object(provider_catalog, "refresh_catalog",
                              side_effect=None if success else OSError()) as refresh:
                page.catalog_button.click()
                wait = QtCore.QDeadlineTimer(3000)
                while not page.catalog_button.isEnabled() and not wait.hasExpired():
                    self.app.processEvents(QtCore.QEventLoop.AllEvents, 10)
                self.assertTrue(page.catalog_button.isEnabled())
                refresh.assert_called_once_with()
                self.assertEqual(page.key_edit.text(), "synthetic-key")
                self.assertEqual(page.model_edit.text(), model)
        page.save_provider()
        self.assertEqual(self.cfg.settings().model, model)
        page.key_edit.setText("new-draft")
        self.choose("anthropic")
        self.assertEqual(page.key_edit.text(), "")
        page.fetcher = Mock()
        page._load_models()
        page.fetcher.assert_not_called()
        self.assertEqual(self.cfg.settings().key, "synthetic-key")
