# -*- coding: utf-8 -*-
"""Phase 3A acceptance tests (C1-C4): model capabilities, presets, UI & credential isolation."""
from __future__ import annotations

import json
import os
import unittest
from dataclasses import replace
from typing import Any, Dict, List, Optional

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtCore, QtWidgets

from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.model_capabilities import (
    CapabilityError,
    CapabilityStore,
    EFFORT_LEVELS,
    SETTINGS_KEY,
    normalize_endpoint,
    resolve_capabilities,
    scope_key,
    validate_endpoint,
)
from bandscope.builtin.agent.settings import AgentSettingsPage
from bandscope.builtin.agent.tools import Rejected


def _ensure_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class DictSettings:
    """In-memory QSettings stand-in for pure isolated tests."""

    def __init__(self, initial: Optional[Dict[str, Any]] = None) -> None:
        self._data: Dict[str, Any] = dict(initial or {})

    def value(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def setValue(self, key: str, value: Any) -> None:
        self._data[key] = value


class FakeProviderStore:
    def __init__(self, providers: Optional[List[Provider]] = None, active: Optional[str] = None) -> None:
        self.providers: List[Provider] = list(providers or [])
        self.active: Optional[str] = active
        self.saved: List[Provider] = []
        self.deleted: List[str] = []

    def list(self):
        return list(self.providers), self.active

    def get(self, provider_id: str) -> Optional[Provider]:
        return next((p for p in self.providers if p.id == provider_id), None)

    def save(self, provider: Provider, *, active: Optional[str] = None) -> None:
        self.saved.append(provider)
        self.providers = [p for p in self.providers if p.id != provider.id] + [provider]
        if active is not None:
            self.active = active
        elif self.active is None:
            self.active = provider.id

    def set_active(self, provider_id: str) -> None:
        if not any(p.id == provider_id for p in self.providers):
            raise ValueError("Unknown provider id")
        self.active = provider_id

    def delete(self, provider_id: str) -> None:
        self.deleted.append(provider_id)
        self.providers = [p for p in self.providers if p.id != provider_id]
        if self.active == provider_id:
            self.active = self.providers[0].id if self.providers else None


class _DummyRuntime:
    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.session = None
        self.auth = type("Auth", (), {"level_value": lambda _self: "ask"})()

    def risk_banner(self):
        return {"visible": False, "rollback_available": False}

    def controller(self):
        raise RuntimeError("not used")


class ModelCapabilitiesUnitTests(unittest.TestCase):
    """C1-C2: compatibility, presets, isolation, reset, delete, and failure preservation."""

    def test_c1_legacy_defaults_and_unsaved_memory_only(self):
        # Single/multi provider with NO capability records: defaults unchanged, no extra cred fields
        settings = DictSettings({"agent/effort": "xhigh"})
        p1 = Provider("a" * 16, "DeepSeek", "https://api.deepseek.com", "deepseek-flash", "sk-test-12345678")
        p2 = Provider("b" * 16, "LabGW", "https://gw.example.org/lab-a/v1", "gpt-5", "sk-gw-12345678")
        store = FakeProviderStore([p1, p2], active=p1.id)
        cfg = AgentConfig(settings=settings, store=store)
        cfg.reload(emit=False)

        self.assertEqual(cfg.effort, "xhigh")
        self.assertEqual(cfg.active().model, "deepseek-flash")
        s1 = cfg.settings()
        caps1 = s1.resolved_capabilities()
        self.assertEqual(caps1.preset, "deepseek")
        self.assertEqual(caps1.preset_source, "auto")
        self.assertTrue(caps1.tool_calling)
        self.assertTrue(caps1.vision)
        self.assertEqual(caps1.image_role, "tool")
        self.assertEqual(caps1.reasoning_format, "deepseek")
        self.assertEqual(caps1.effort_levels, EFFORT_LEVELS)
        self.assertEqual(caps1.output_field, "max_tokens")
        self.assertTrue(caps1.stream_usage)
        self.assertEqual(caps1.tested_status, "untested")
        self.assertTrue(s1.supports_plot())

        # Official DeepSeek non-flash model does NOT get default vision
        p1_chat = replace(p1, model="deepseek-chat")
        store.save(p1_chat, active=p1.id)
        cfg.reload(emit=False)
        self.assertFalse(cfg.settings().supports_plot())

        # Custom endpoint choosing deepseek preset does NOT get default vision
        custom_ds = resolve_capabilities(p2.id, p2.endpoint, "deepseek-flash", {"preset": "deepseek", "fields": {}})
        self.assertFalse(custom_ds.vision)
        self.assertEqual(custom_ds.reasoning_format, "deepseek")

        # Unsaved provider overrides live in memory only and vanish on reopen
        unsaved_id = "c" * 16
        cfg.set_unsaved(Provider(unsaved_id, "Temp", "http://localhost:8000/v1", "local-vl", ""))
        cfg.save_capability(unsaved_id, "http://localhost:8000/v1", "local-vl", "generic", {"vision": True, "image_role": "user"})
        self.assertTrue(cfg.capabilities(cfg.unsaved).vision)
        self.assertNotIn(f"agent/{SETTINGS_KEY}", settings._data)

        reopened = AgentConfig(settings=settings, store=store)
        reopened.reload(emit=False)
        reopened.set_unsaved(Provider(unsaved_id, "Temp", "http://localhost:8000/v1", "local-vl", ""))
        self.assertFalse(reopened.capabilities(reopened.unsaved).vision)

    def test_c2_scoping_case_paths_reset_delete_and_storage_privacy(self):
        settings = DictSettings()
        p1 = Provider("1" * 16, "GW-1", "https://GW.Example.COM:443/lab-a/v1/", "Model-X", "sk-secret-alpha-12345")
        p2 = Provider("2" * 16, "GW-2", "https://gw.example.com/lab-a/v1", "Model-X", "sk-secret-beta-67890")
        store = FakeProviderStore([p1, p2], active=p1.id)
        cfg = AgentConfig(settings=settings, store=store)
        cfg.reload(emit=False)

        # Canonicalization matches scheme/host case, default port, trailing slash ONLY
        self.assertEqual(
            normalize_endpoint("HTTPS://GW.Example.COM:443/lab-a/v1/"),
            "https://gw.example.com/lab-a/v1",
        )
        # Path prefix and case remain strictly distinct
        self.assertNotEqual(
            normalize_endpoint("https://gw.example.com/lab-a/v1"),
            normalize_endpoint("https://gw.example.com/Lab-A/v1"),
        )
        self.assertNotEqual(
            normalize_endpoint("https://gw.example.com/lab-a/v1"),
            normalize_endpoint("https://gw.example.com/lab-b/v1"),
        )
        # Model IDs are case-sensitive
        self.assertNotEqual(
            scope_key(p1.id, p1.endpoint, "Model-X"),
            scope_key(p1.id, p1.endpoint, "model-x"),
        )

        # Save distinct overrides for two models under p1 and same model under p2
        cfg.save_capability(p1.id, p1.endpoint, "Model-X", "openai", {"vision": True, "image_role": "user"})
        cfg.save_capability(p1.id, "https://gw.example.com/lab-a/v1", "Model-Y", "text_only", {"response_mode": "json"})
        cfg.save_capability(p2.id, p2.endpoint, "Model-X", "generic", {"stream_usage": False})

        # Equivalent URL hits p1/Model-X override
        caps_equiv = cfg.capability_store.resolve(p1.id, "https://gw.example.com/lab-a/v1", "Model-X")
        self.assertTrue(caps_equiv.vision)
        self.assertEqual(caps_equiv.image_role, "user")
        self.assertEqual(caps_equiv.output_field, "max_completion_tokens")

        # Case-different path does NOT hit override
        caps_diff_path = cfg.capability_store.resolve(p1.id, "https://gw.example.com/Lab-A/v1", "Model-X")
        self.assertFalse(caps_diff_path.vision)
        self.assertEqual(caps_diff_path.preset, "generic")

        # Same model name on p2 is isolated
        caps_p2 = cfg.capability_store.resolve(p2.id, p2.endpoint, "Model-X")
        self.assertFalse(caps_p2.vision)
        self.assertFalse(caps_p2.stream_usage)

        # Stored blob contains NO keys, NO full URLs, NO headers, NO images
        raw_blob = settings._data[f"agent/{SETTINGS_KEY}"]
        self.assertNotIn("sk-secret-alpha-12345", raw_blob)
        self.assertNotIn("gw.example.com", raw_blob.lower())
        self.assertNotIn("/lab-a/v1", raw_blob)

        # Invalid save fails without overwriting previous valid config
        with self.assertRaises(CapabilityError) as ctx:
            cfg.save_capability(p1.id, p1.endpoint, "Model-X", "generic", {"tool_calling": False, "vision": True})
        self.assertEqual(ctx.exception.field, "vision")
        self.assertTrue(cfg.capability_store.resolve(p1.id, p1.endpoint, "Model-X").vision)

        # Reopen preserves overrides
        cfg2 = AgentConfig(settings=settings, store=store)
        cfg2.reload(emit=False)
        self.assertTrue(cfg2.capability_store.resolve(p1.id, p1.endpoint, "Model-X").vision)
        self.assertEqual(cfg2.capability_store.resolve(p1.id, p1.endpoint, "Model-Y").response_mode, "json")

        # Reset single model leaves other model & p2 untouched
        cfg2.reset_capability(p1.id, p1.endpoint, "Model-X")
        self.assertFalse(cfg2.capability_store.resolve(p1.id, p1.endpoint, "Model-X").vision)
        self.assertEqual(cfg2.capability_store.resolve(p1.id, p1.endpoint, "Model-Y").response_mode, "json")
        self.assertFalse(cfg2.capability_store.resolve(p2.id, p2.endpoint, "Model-X").stream_usage)

        # Delete provider cleans up only that provider's overrides
        cfg2.delete(p1.id)
        self.assertEqual(cfg2.capability_store.resolve(p1.id, p1.endpoint, "Model-Y").preset, "generic")
        self.assertFalse(cfg2.capability_store.resolve(p2.id, p2.endpoint, "Model-X").stream_usage)

    def test_c3_validation_and_corrupted_store(self):
        # tool_calling=False + vision=True
        with self.assertRaises(CapabilityError) as ctx:
            resolve_capabilities("p", "https://gw.example.org/v1", "m", {
                "preset": "generic", "fields": {"tool_calling": False, "vision": True},
            })
        self.assertEqual(ctx.exception.field, "vision")

        # response_mode=json + stream_usage=True
        with self.assertRaises(CapabilityError) as ctx:
            resolve_capabilities("p", "https://gw.example.org/v1", "m", {
                "preset": "generic", "fields": {"response_mode": "json", "stream_usage": True},
            })
        self.assertEqual(ctx.exception.field, "stream_usage")

        # reasoning_format=omit with non-empty effort_levels
        with self.assertRaises(CapabilityError) as ctx:
            resolve_capabilities("p", "https://gw.example.org/v1", "m", {
                "preset": "generic", "fields": {"reasoning_format": "omit", "effort_levels": ["high"]},
            })
        self.assertEqual(ctx.exception.field, "effort_levels")

        # reasoning_format=effort with empty effort_levels
        with self.assertRaises(CapabilityError) as ctx:
            resolve_capabilities("p", "https://gw.example.org/v1", "m", {
                "preset": "generic", "fields": {"reasoning_format": "effort", "effort_levels": []},
            })
        self.assertEqual(ctx.exception.field, "effort_levels")

        # max_output_tokens >= context_window
        with self.assertRaises(CapabilityError) as ctx:
            resolve_capabilities("p", "https://gw.example.org/v1", "m", {
                "preset": "generic", "fields": {"context_window": 8000, "max_output_tokens": 8000},
            })
        self.assertEqual(ctx.exception.field, "max_output_tokens")

        # Unknown schema version blocks use (does NOT silently enable defaults)
        bad_settings = DictSettings({f"agent/{SETTINGS_KEY}": json.dumps({"version": 99, "entries": {}})})
        bad_store = CapabilityStore(bad_settings)
        with self.assertRaises(CapabilityError) as ctx:
            bad_store.resolve("p", "https://api.deepseek.com", "deepseek-flash")
        self.assertEqual(ctx.exception.field, "version")

        # Corrupted JSON blocks use
        corrupt_settings = DictSettings({f"agent/{SETTINGS_KEY}": "{not-json"})
        corrupt_store = CapabilityStore(corrupt_settings)
        with self.assertRaises(CapabilityError):
            corrupt_store.resolve("p", "https://api.deepseek.com", "deepseek-flash")

    def test_c4_endpoint_validation_and_duplicate_terminal_paths(self):
        for bad in (
            "http://remote.example.com/v1",
            "https://user:pass@remote.example.com/v1",
            "https://remote.example.com/v1?key=123",
            "https://remote.example.com/v1#frag",
            "https://remote.example.com/v1/chat/completions",
            "https://remote.example.com/v1/models",
            "https://remote.example.com/chat/completions/chat/completions",
            "",
        ):
            with self.assertRaises(Rejected, msg=f"Should reject {bad!r}"):
                validate_endpoint(bad)
        # Valid loopback HTTP and custom prefix HTTPS
        self.assertEqual(normalize_endpoint("http://localhost:8080/v1/"), "http://localhost:8080/v1")
        self.assertEqual(normalize_endpoint("http://127.0.0.1:11434/v1"), "http://127.0.0.1:11434/v1")
        self.assertEqual(normalize_endpoint("http://[::1]:8000/v1"), "http://[::1]:8000/v1")
        self.assertEqual(normalize_endpoint("https://gw.example.com/LabA/v1/"), "https://gw.example.com/LabA/v1")


class SettingsAndEffortUiTests(unittest.TestCase):
    """C3-C4 UI tests: settings capability draft isolation, effort fallback, endpoint key clearing & late list."""

    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_c3_settings_save_switch_and_effort_fallback_preserves_preference(self):
        settings = DictSettings({"agent/effort": "xhigh"})
        p1 = Provider("1" * 16, "Official", "https://api.deepseek.com", "deepseek-flash", "sk-official-11111")
        p2 = Provider("2" * 16, "GW", "https://gw.example.org/v1", "reason-mini", "sk-gw-22222")
        store = FakeProviderStore([p1, p2], active=p1.id)
        cfg = AgentConfig(settings=settings, store=store)
        cfg.reload(emit=False)

        page = AgentSettingsPage(runtime=_DummyRuntime(cfg))
        page.refresh_providers(select_id=p2.id)
        self.app.processEvents()

        # Configure p2/reason-mini with only low/high effort levels
        page.cap_toggle.setChecked(True)
        idx = page.cap_reasoning_format.findData("effort")
        page.cap_reasoning_format.setCurrentIndex(idx)
        for lvl, cb in page.cap_effort_checks.items():
            cb.setChecked(lvl in ("low", "high"))
        self.assertTrue(page.save_capability())

        # Verify draft on model A does not leak when switching to model B
        page.cap_vision.setChecked(True)
        page.model_edit.setText("other-model")
        self.app.processEvents()
        self.assertFalse(page.cap_vision.isChecked())
        self.assertFalse(cfg.capability_store.resolve(p2.id, p2.endpoint, "other-model").vision)

        # Invalid combination fails inline and keeps draft
        page.cap_tool_calling.setChecked(False)
        page.cap_vision.setChecked(True)
        self.assertFalse(page.save_capability())
        self.assertIn("vision", page.cap_status.text())
        self.assertTrue(page.cap_vision.isChecked())

        # Top-bar effort combo fallback: saved preference xhigh is NOT overwritten
        class _MiniCtrl:
            def __init__(self, c):
                self.session = type("S", (), {"work_mode": "analysis", "entries": [], "target": None})()
                self.state = "idle"
                self.effort = c.effort
            def set_effort(self, e):
                self.effort = e
        cfg.set_active(p2.id)
        self.assertEqual(cfg.effort, "xhigh")
        self.assertIsNone(cfg.effective_effort())

        # Use AgentDialog._sync_effort via lightweight shim (no full window construction needed)
        dlg = type("_DlgShim", (), {
            "runtime": _DummyRuntime(cfg),
            "controller": _MiniCtrl(cfg),
            "effort_combo": QtWidgets.QComboBox(),
            "refresh_status": lambda _self: None,
        })()
        AgentDialog._sync_effort(dlg)
        self.assertTrue(dlg.effort_combo.isEnabled())
        self.assertEqual(dlg.effort_combo.currentText(), "服务默认")
        self.assertEqual(dlg.effort_combo.currentData(), "")
        self.assertEqual(cfg.effort, "xhigh")  # Preference preserved!

        # Switching back to official DeepSeek restores xhigh automatically
        cfg.set_active(p1.id)
        AgentDialog._sync_effort(dlg)
        self.assertTrue(dlg.effort_combo.isEnabled())
        self.assertEqual(dlg.effort_combo.currentData(), "xhigh")

        page.deleteLater()
        dlg.effort_combo.deleteLater()

    def test_c4_endpoint_change_clears_key_and_rejects_late_models(self):
        settings = DictSettings()
        p1 = Provider("1" * 16, "RemoteA", "https://a.example.org/v1", "m1", "sk-old-secret-99999")
        store = FakeProviderStore([p1], active=p1.id)
        cfg = AgentConfig(settings=settings, store=store)
        cfg.reload(emit=False)

        page = AgentSettingsPage(runtime=_DummyRuntime(cfg))
        page.refresh_providers(select_id=p1.id)
        self.app.processEvents()

        captured = []
        page.fetcher = lambda key, endpoint: (captured.append((key, endpoint)) or ["stale-model"])

        # Change endpoint to a different remote URL with empty key
        page.endpoint_edit.setText("https://b.example.org/v1")
        self.app.processEvents()
        self.assertEqual(page.key_edit.text(), "")

        # Fetching models must NOT send old key to new URL
        page._load_models()
        self.app.processEvents()
        self.assertEqual(captured, [])
        self.assertIn("密钥", page.provider_status.text())

        # Saving new remote URL with empty key must fail (missing_key), old provider untouched
        page.save_provider()
        self.assertIn("密钥", page.provider_status.text())
        self.assertEqual(store.get(p1.id).endpoint, "https://a.example.org/v1")
        self.assertEqual(store.get(p1.id).key, "sk-old-secret-99999")

        # Switching to loopback HTTP with empty key must NOT send old token
        page.endpoint_edit.setText("http://127.0.0.1:8080/v1")
        self.app.processEvents()
        _target, fetch_key, fetch_ep, _canon = page._resolve_fetch_target()
        self.assertEqual(fetch_key, "")
        self.assertEqual(fetch_ep, "http://127.0.0.1:8080/v1")

        # Late model list for old endpoint/seq must NOT overwrite current editor state
        page._active_fetch_seqs[f"{p1.id}|https://a.example.org/v1"] = 1
        page._apply_models_scoped(1, p1.id, "https://a.example.org/v1", ["old-model-only"])
        self.assertNotIn("old-model-only", [page.model_combo.itemText(i) for i in range(page.model_combo.count())])
        self.assertNotIn(p1.id, cfg.models)

        # Manual model entry still works after failure
        page.model_edit.setText("manual-local-model")
        page.save_provider()
        self.assertEqual(store.get(p1.id).endpoint, "http://127.0.0.1:8080/v1")
        self.assertEqual(store.get(p1.id).key, "")
        self.assertEqual(store.get(p1.id).model, "manual-local-model")

        page.deleteLater()


if __name__ == "__main__":
    unittest.main()
