"""Offline and synthetic models.dev catalog checks. No provider credentials."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from bandscope.builtin.agent import provider_catalog as catalog


def _model(**changes):
    return {
        "modalities": {"input": ["text", "image"], "output": ["text"]},
        "tool_call": True, "reasoning": True, "limit": {"context": 64000, "output": 4096},
        **changes,
    }


def _provider(**changes):
    return {
        "name": "Example", "npm": "@ai-sdk/openai-compatible", "api": "https://example.org/v1",
        "models": {"fresh": _model()}, **changes,
    }


class ProviderCatalogTests(unittest.TestCase):
    def setUp(self):
        # Exercise the first-load path even if other settings tests ran before us.
        current = patch.object(catalog, "_current", ())
        current.start()
        self.addCleanup(current.stop)
        network = patch.object(catalog.http.client, "HTTPSConnection")
        self.connect = network.start()
        self.addCleanup(network.stop)

    def test_bundled_first_six_and_usable_models(self):
        presets = catalog.presets()
        self.assertEqual([(p.id, p.name, p.api) for p in presets[:6]], [
            ("deepseek", "DeepSeek", "openai-completions"),
            ("moonshotai-cn", "月之暗面", "openai-completions"),
            ("zhipuai", "智谱", "openai-completions"),
            ("minimax-cn", "MiniMax", "anthropic-messages"),
            ("openai", "OpenAI", "openai-responses"),
            ("anthropic", "Anthropic", "anthropic-messages"),
        ])
        self.assertEqual(presets[0].models[0], "deepseek-flash")
        self.assertEqual(catalog.get_preset("openrouter").api, "openai-completions")
        self.assertIsNone(catalog.get_preset("custom"))
        self.assertEqual(len({p.name.casefold() for p in presets}), len(presets))
        self.assertEqual(len({p.id for p in presets}), len(presets))
        for preset in presets:
            self.assertLessEqual(len(preset.name), 40)
            self.assertTrue(preset.endpoint.startswith("https://"))
            self.assertEqual(catalog.normalize_endpoint(preset.endpoint), preset.endpoint)
            self.assertTrue(preset.models)
            self.assertIsNotNone(preset.model_info(preset.models[0]))
            self.assertIsNone(preset.model_info("missing-model-for-this-test"))
        self.connect.assert_not_called()

    def test_snapshot_protocols_and_provider_field_validation(self):
        canonical = _provider(npm="@ai-sdk/openai")
        canonical.pop("api")
        result = catalog._parse_catalog({
            "other": canonical,
            "openai": canonical,
            "anthropic": _provider(npm="@ai-sdk/anthropic", api="https://example.org/anthropic/v1"),
            "bad": _provider(npm="@ai-sdk/google"),
            "loopback": _provider(api="http://127.0.0.1:8080"),
            "template": _provider(api="https://${ORG}.example.org/v1"),
            "userinfo": _provider(api="https://user@example.org/v1"),
            "malformed": _provider(id="other-id"),
            "dup": _provider(name="OPENAI"),
            "unusable": _provider(models={"no-tools": _model(tool_call=False)}),
        })
        self.assertEqual([(p.id, p.endpoint, p.api) for p in result], [
            ("openai", "https://api.openai.com/v1", "openai-responses"),
            ("anthropic", "https://example.org/anthropic", "anthropic-messages"),
        ])

    def test_filters_and_orders_models_and_exposes_limits(self):
        provider, = catalog._parse_catalog({"example": _provider(models={
            "retired": _model(status="deprecated"),
            "beta": _model(status="beta", release_date="2026-01-05"),
            "old": _model(release_date="2026-01-01", limit={"context": True, "output": -2}),
            "new": _model(release_date="2026-01-02"),
            "vision-only": _model(modalities={"input": ["text"], "output": ["image"]}),
            "needs-other-api": _model(provider={"npm": "@ai-sdk/anthropic"}),
            "needs-responses": _model(provider={"shape": "responses"}),
            "needs-other-host": _model(provider={"api": "https://other.example.org"}),
            "no-tools": _model(tool_call="true"),
            "no-meta": None,
        })})
        self.assertEqual(provider.models, ("new", "old", "beta"))
        self.assertEqual(provider.model_info("new"), catalog.ModelInfo(64000, 4096, True, True))
        self.assertEqual(provider.model_info("old"), catalog.ModelInfo(None, None, True, True))

    def test_refresh_updates_only_exact_provider_matches(self):
        old = catalog.presets()
        conn = self.connect.return_value
        response = conn.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps({
            "deepseek": _provider(api="https://api.deepseek.com"),
            "moonshotai-cn": _provider(api="https://untrusted.example.org/v1"),
            "zhipuai": _provider(api=old[2].endpoint, npm="@ai-sdk/openai"),
            "unreviewed": _provider(name="Another provider"),
        }).encode()
        result = catalog.refresh_catalog()
        self.assertIs(result, catalog.presets())
        self.assertEqual(result[0].models, ("fresh",))
        self.assertEqual(result[0].name, old[0].name)
        self.assertEqual(result[1:], old[1:])
        self.assertEqual(old[0].models[0], "deepseek-flash")
        self.connect.assert_called_once_with("models.dev", timeout=15)
        conn.request.assert_called_once_with("GET", "/api.json", headers={"Accept": "application/json"})
        response.read.assert_called_once_with(catalog._MAX_BYTES + 1)
        conn.close.assert_called_once_with()

    def test_refresh_failure_preserves_previous_snapshot(self):
        old = catalog.presets()
        conn = self.connect.return_value
        response = conn.getresponse.return_value
        with patch.object(catalog, "_MAX_BYTES", 32):
            for status, data in ((302, b""), (200, b"bad"), (200, b"{}"), (200, b"[]" * 17)):
                with self.subTest(status=status, size=len(data)):
                    response.status = status
                    response.read.return_value = data
                    with self.assertRaises((ValueError, OSError)):
                        catalog.refresh_catalog()
                    self.assertIs(old, catalog.presets())
        self.assertEqual(conn.close.call_count, 4)
