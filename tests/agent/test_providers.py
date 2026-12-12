import json
import unittest
from unittest.mock import patch

from bandscope.agent.credentials import (
    Provider, ProviderStore, _write, default_name,
)
from bandscope.agent.deepseek import Settings
from bandscope.agent.tools import Rejected


class ProviderStoreTests(unittest.TestCase):
    def setUp(self):
        self.records = {}
        for name, side_effect in (
                ("_api", lambda: object()),
                ("_read", lambda api, target: self.records.get(target)),
                ("_write", lambda api, target, data: self.records.__setitem__(
                    target, json.loads(json.dumps(data)))),
                ("_delete", lambda api, target: self.records.pop(target, None))):
            patcher = patch(f"bandscope.agent.credentials.{name}", side_effect=side_effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = ProviderStore("Test/Agent/ModelAPI")

    def provider(self, name, endpoint="https://api.deepseek.com", key="fixture-only", model="deepseek-flash"):
        return Provider(ProviderStore.new_id(), name, endpoint, model, key)

    def test_several_providers_with_their_own_keys(self):
        self.assertEqual(self.store.list(), ([], None))
        first = self.provider("DeepSeek")
        second = self.provider("本机", "http://localhost:11434/v1", "", "qwen")
        self.store.save(first)
        self.store.save(second)
        providers, active = self.store.list()
        self.assertEqual([(p.name, p.key) for p in providers], [("DeepSeek", "fixture-only"), ("本机", "")])
        self.assertEqual(active, first.id)
        self.store.set_active(second.id)
        self.assertEqual(self.store.list()[1], second.id)
        self.assertEqual(self.store.get(second.id).settings(), Settings("", "http://localhost:11434/v1", "qwen"))
        self.store.delete(first.id)
        self.assertEqual(self.store.list(), ([second], second.id))
        self.store.delete(second.id)
        self.assertEqual(self.store.list(), ([], None))
        self.assertIsNone(self.store.get(first.id))

    def test_new_provider_can_be_saved_as_active(self):
        first = self.provider("A")
        self.store.save(first)
        second = self.provider("B")
        self.store.save(second, active=second.id)
        self.assertEqual(self.store.list()[1], second.id)
        with self.assertRaises(ValueError):
            self.store.set_active("0" * 16)

    def test_saved_key_is_never_printed(self):
        provider = self.provider("DeepSeek", key="secret-fixture")
        self.store.save(provider)
        self.assertNotIn("secret-fixture", repr(provider))
        self.assertNotIn("secret-fixture", repr(self.store.list()[0][0]))

    def test_legacy_single_profile_is_migrated_once(self):
        self.records[self.store.legacy_target] = {"key": "legacy-fixture", "endpoint": "https://api.deepseek.com",
                                                  "model": "deepseek-flash"}
        providers, active = self.store.list()
        self.assertEqual([(p.name, p.key) for p in providers], [("DeepSeek", "legacy-fixture")])
        self.assertEqual(active, providers[0].id)
        self.assertNotIn(self.store.legacy_target, self.records)
        self.assertEqual(self.store.list()[0][0].key, "legacy-fixture")

    def test_unreadable_entries_are_skipped(self):
        good = self.provider("好")
        broken = self.provider("坏")
        self.store.save(good)
        self.store.save(broken)
        self.records[self.store._target(broken.id)] = {"name": "坏"}
        self.assertEqual([p.name for p in self.store.list()[0]], ["好"])
        self.records[self.store.index_target] = {"order": ["x"], "active": None}
        with self.assertRaises(OSError):
            self.store.list()

    def test_validation(self):
        cases = [
            (self.provider(" ", key="k"), "invalid_provider"),
            (self.provider("x" * 41, key="k"), "invalid_provider"),
            (self.provider("A", key=""), "missing_key"),
            (self.provider("A", key="密钥"), "invalid_key"),
            (self.provider("A", key="line\nbreak"), "invalid_key"),
            (self.provider("A", "http://somewhere.invalid", "k"), "invalid_service"),
            (self.provider("A", model=" "), "invalid_service"),
        ]
        for provider, code in cases:
            with self.assertRaisesRegex(Rejected, code):
                self.store.save(provider)
        self.assertEqual(self.records, {})

    def test_oversized_credential_is_refused_before_any_write(self):
        with self.assertRaisesRegex(Rejected, "profile_too_large"):
            _write(None, "target", {"key": "x" * 3000})

    def test_default_names(self):
        self.assertEqual(default_name("https://api.deepseek.com"), "DeepSeek")
        self.assertEqual(default_name("https://openrouter.ai/api/v1"), "OpenRouter")
        self.assertEqual(default_name("http://127.0.0.1:11434/v1"), "本机服务")
        self.assertEqual(default_name("https://api.example.com/v1"), "example.com")


if __name__ == "__main__":
    unittest.main()
