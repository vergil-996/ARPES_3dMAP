"""Credential compatibility and models.dev integration without live credentials."""
from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from bandscope.builtin.agent import credentials
from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.credentials import Provider, ProviderStore
from bandscope.builtin.agent.model_capabilities import resolve_capabilities, validate_endpoint
from bandscope.builtin.agent.provider_catalog import ModelInfo, ProviderPreset
from bandscope.builtin.agent.tools import Rejected


class ProviderConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.records = {}
        for name, side_effect in (
            ("_api", lambda: object()),
            ("_read", lambda api, target: self.records.get(target)),
            ("_write", lambda api, target, data: self.records.__setitem__(target, data)),
            ("_delete", lambda api, target: self.records.pop(target, None)),
        ):
            self.enterContext(patch.object(credentials, name, side_effect=side_effect))
        self.store = ProviderStore(prefix="isolated")
        self.config = AgentConfig(store=self.store)
        self.provider = Provider("a" * 16, "Example", "https://example.org/v1", "vision", "opaque-secret",
                                 api="openai-responses", preset_id="example")
        self.preset = ProviderPreset("example", "Example", self.provider.api, self.provider.endpoint,
                                     ("vision", "small"), (ModelInfo(131072, 65536, True, True),
                                                           ModelInfo(16384, 2048, False, False)))
        self.lookup = self.enterContext(patch("bandscope.builtin.agent.config.get_preset",
                                              return_value=self.preset))

    def test_legacy_profiles_keep_original_address_and_chat_protocol(self):
        provider = replace(self.provider, name="OpenAI", api="openai-completions", preset_id="")
        raw = {"name": provider.name, "key": provider.key, "model": provider.model, "endpoint": provider.endpoint}
        self.records[self.store._target(provider.id)] = raw
        self.records[self.store.index_target] = {"order": [provider.id], "active": provider.id}
        self.config.reload(emit=False)
        self.assertEqual(self.config.current(), provider)
        self.assertEqual(self.config.settings().api, "openai-completions")
        self.assertEqual(self.config.settings().endpoint, provider.endpoint)
        self.assertNotIn(provider.id, self.config.models)
        self.assertEqual(credentials._record(provider), raw)
        self.lookup.assert_not_called()
        with self.assertRaises(Rejected):
            self.store.save(replace(provider, api="unknown"))
        for path in ("messages", "responses", "chat/completions", "models"):
            with self.subTest(path=path), self.assertRaises(Rejected):
                validate_endpoint(f"https://api.example.org/v1/{path}/")

    def test_round_trip_and_dialog_models_after_restart_and_switch(self):
        p = self.provider
        self.config.save(p)
        self.assertEqual(self.config.models[p.id], list(self.preset.models))
        self.assertNotIn(p.key, repr(self.config.active()))
        second = Provider("b" * 16, "Custom", "https://second.example.org", "assistant", "another",
                          api="anthropic-messages")
        self.config.save(second)
        self.config.set_active(second.id)
        restored = AgentConfig(store=self.store)
        restored.reload(emit=False)
        self.assertEqual(restored.settings().api, second.api)
        self.assertNotIn(second.id, restored.models)
        restored.set_active(p.id)
        self.assertEqual(restored.models[p.id], list(self.preset.models))
        self.assertEqual(restored.active(), p)
        self.assertEqual(restored.settings().api, p.api)
        self.assertEqual(restored.settings().key, p.key)
        self.assertNotIn(p.key, repr(restored.settings()))
        restored.set_model("small")
        self.assertEqual(restored.current(), replace(p, model="small"))
        self.assertEqual(restored.settings().resolved_capabilities().max_output_tokens, 2048)
        self.assertEqual(restored.effective_context(), 16384)
        self.assertFalse(restored.settings().supports_plot())
        self.lookup.return_value = replace(self.preset, models=("new-model",), _metadata=())
        restored.refresh_preset_models()
        self.assertEqual(restored.models[p.id], ["new-model"])
        self.assertEqual(restored.settings().model, "small")

    def test_manual_overrides_win_and_protocol_change_isolates_state(self):
        p = self.provider
        self.config.save(p)
        self.assertTrue(self.config.settings().supports_plot())
        self.assertEqual(self.config.capabilities().image_role, "user")
        self.assertEqual(self.config.effective_context(), 131072)
        self.assertEqual(self.config.capabilities().effective_max_output(), 8192)
        self.config.save_capability(p.id, p.endpoint, p.model, "auto", {"vision": False, "context_window": 32768})
        self.assertFalse(self.config.settings().supports_plot())
        self.assertEqual(self.config.effective_context(), 32768)
        self.config.set_temp_key(p.id, "temporary-key")
        old_generation = self.config.provider_credential_generation(p.id)
        old_recipient = self.config.recipient_key()
        other = replace(p, api="openai-completions", preset_id="")
        self.config.save(other)
        self.assertFalse(self.config.temp_keys)
        self.assertFalse(self.config.models)
        self.assertNotEqual(self.config.recipient_key(), old_recipient)
        self.assertGreater(self.config.provider_credential_generation(p.id), old_generation)
        self.assertIsNone(self.config.capability_override(p.id, p.endpoint, p.model))
        self.config.save(p)
        self.assertEqual(self.config.effective_context(), 32768)
        self.assertTrue(self.config.reset_capability(p.id, p.endpoint, p.model))
        self.assertTrue(self.config.settings().supports_plot())
        self.assertEqual(self.config.effective_context(), 131072)

    def test_external_change_rejects_stale_target_and_clears_cached_models(self):
        p = self.provider
        self.config.save(p)
        self.config.set_temp_key(p.id, "temporary-key")
        self.store.save(replace(p, endpoint="https://changed.example.org/v1", key="replacement"))
        with self.assertRaises(Rejected) as cm:
            self.config.settings()
        self.assertEqual(cm.exception.code, "profile_changed")
        self.assertFalse(self.config.temp_keys)
        self.assertFalse(self.config.models)
        self.assertFalse(self.config.settings().supports_plot())
        self.assertEqual(self.config.settings().key, "replacement")

    def test_failed_model_selection_does_not_create_a_phantom_model(self):
        self.config.save(self.provider)
        with patch.object(self.store, "save", side_effect=OSError("credentials unavailable")):
            with self.assertRaises(OSError):
                self.config.set_model("small")
        self.assertEqual(self.config.active(), self.provider)
        self.assertEqual(self.config.settings().model, self.provider.model)
        with patch.object(self.store, "save", return_value=None):
            with self.assertRaises(Rejected) as failure:
                self.config.set_model("small")
        self.assertEqual(failure.exception.code, "profile_changed")
        self.assertEqual(self.config.settings().model, self.provider.model)

    def test_model_switch_rejects_stale_connections_but_keeps_a_rotated_key(self):
        p = self.provider
        for changed in (replace(p, api="anthropic-messages"),
                        replace(p, endpoint="https://changed.example.org/v1"),
                        replace(p, model="another")):
            with self.subTest(changed=changed):
                self.config.save(p)
                self.store.save(changed)
                with self.assertRaises(Rejected) as failure:
                    self.config.set_model("small")
                self.assertEqual(failure.exception.code, "profile_changed")
                self.assertEqual(self.config.active(), changed)
                self.assertEqual(self.store.get(p.id), changed)
        self.config.save(p)
        self.store.save(replace(p, key="rotated-key"))
        self.config.set_model("small")
        self.assertEqual(self.config.settings().key, "rotated-key")
        self.assertEqual(self.config.settings().model, "small")
        self.store.save(p)
        with self.assertRaises(Rejected) as failure:
            self.config.settings()
        self.assertEqual(failure.exception.code, "profile_changed")
        self.assertEqual(self.config.active(), p)

    def test_minimax_effort_only_on_known_native_endpoints(self):
        for addr, native in (("https://api.minimax.cn/anthropic", True),
                             ("https://api.minimax.io/anthropic/v1", True),
                             ("https://api.minimax.cn.example.org/anthropic", False)):
            with self.subTest(addr=addr):
                caps = resolve_capabilities("", addr, "MiniMax-M4", api="anthropic-messages")
                self.assertEqual(caps.supports_effort(), native)
                self.assertEqual(caps.resolve_effort("max"), "max" if native else None)
                self.assertIsNone(caps.resolve_effort("off"))

    def test_tool_chain_reasoning_only_for_official_chat_routes(self):
        for base in ("https://api.moonshot.cn/v1", "https://api.kimi.ai/coding/v1",
                     "https://open.bigmodel.cn/api/paas/v4", "https://api.z.ai/api/coding/paas/v4"):
            with self.subTest(base=base):
                caps = resolve_capabilities("", base, "kimi-k3.2-flash")
                self.assertTrue(caps.replay_tool_reasoning)
                self.assertNotIn("replay_tool_reasoning", caps.summary_dict())
                self.assertFalse(resolve_capabilities("", base + "/other", "x").replay_tool_reasoning)
                self.assertFalse(resolve_capabilities("", base, "x", api="openai-responses").replay_tool_reasoning)
        kimi = resolve_capabilities("", "https://api.moonshot.cn/v1", "kimi-k3.2-flash")
        self.assertEqual(kimi.effort_levels, ("low", "medium", "high", "xhigh", "max"))
