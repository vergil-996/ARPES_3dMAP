"""Window-scoped agent configuration shared by the chat window and its settings page."""
from __future__ import annotations

from dataclasses import replace
from urllib.parse import urlsplit

from PyQt5.QtCore import QObject, pyqtSignal

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import DEFAULT_CONTEXT, MAX_CONTEXT, MIN_CONTEXT, Settings
from bandscope.agent.sessions import SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.agent.tools import Rejected

MAX_STEPS = 500
MAX_SESSION_TOKENS = 100_000_000
_GROUP = "agent"
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _int(settings, key, default, low, high):
    try:
        value = int(settings.value(f"{_GROUP}/{key}", default))
    except (TypeError, ValueError):
        return default
    return min(max(value, low), high)


class AgentConfig(QObject):
    """Providers from Credential Manager, limits from app settings, grants for this window."""

    changed = pyqtSignal()

    def __init__(self, settings=None, store=None, sessions=None, parent=None, skill_store=None):
        super().__init__(parent)
        self._settings = settings
        self.store = store if store is not None else ProviderStore()
        self.sessions = sessions if sessions is not None else SessionStore()
        self.skill_store = skill_store if skill_store is not None else SkillStore()
        self.effort = "max"
        self.providers = []
        self.active_id = None
        self.unavailable = False
        self.models = {}
        self.temp_keys = {}
        self.unsaved = None
        self.directory = None
        self.context_tokens = DEFAULT_CONTEXT
        self.steps = 0
        self.session_tokens = 0
        self.chat_only = False
        if settings is not None:
            self.context_tokens = _int(settings, "context_tokens", DEFAULT_CONTEXT, MIN_CONTEXT, MAX_CONTEXT)
            self.steps = _int(settings, "steps", 0, 0, MAX_STEPS)
            self.session_tokens = _int(settings, "session_tokens", 0, 0, MAX_SESSION_TOKENS)
            self.chat_only = settings.value(f"{_GROUP}/chat_only", False) in (True, "true", "1", 1)
        self.reload(emit=False)

    # ------------------------------------------------------------------ providers

    def reload(self, emit=True):
        try:
            self.providers, self.active_id = self.store.list()
            self.unavailable = False
        except (OSError, ValueError):
            self.providers, self.active_id, self.unavailable = [], None, True
        if emit:
            self.changed.emit()

    def active(self):
        if self.active_id is None:
            return None
        return next((provider for provider in self.providers if provider.id == self.active_id), None)

    def current(self):
        """The provider requests go to: the active one, or an unsaved fallback."""
        return self.active() or self.unsaved

    def settings(self):
        """Settings for the active provider, re-read so a rotated key takes effect."""
        provider = self.active()
        if provider is None:
            if self.unsaved is None:
                raise Rejected("no_provider")
            provider = self.unsaved
        elif not self.unavailable:
            try:
                fresh = self.store.get(provider.id)
            except (OSError, ValueError):
                fresh = None
            if fresh is None:
                self.reload()
                raise Rejected("profile_changed")
            provider = fresh
        key = provider.key or self.temp_keys.get(provider.id, "")
        if not key and urlsplit(provider.endpoint).hostname not in _LOCAL_HOSTS:
            raise Rejected("missing_key")
        settings = Settings(key, provider.endpoint, provider.model)
        settings.url()
        return settings

    def save(self, provider, *, active=None):
        self.store.save(provider, active=active)
        self.temp_keys.pop(provider.id, None)
        self.unsaved = None
        self.models.pop(provider.id, None)
        self.reload()

    def delete(self, provider_id):
        self.store.delete(provider_id)
        self.temp_keys.pop(provider_id, None)
        self.models.pop(provider_id, None)
        self.reload()

    def set_active(self, provider_id):
        if provider_id == self.active_id or not any(p.id == provider_id for p in self.providers):
            return
        self.store.set_active(provider_id)
        self.reload()

    def set_model(self, model):
        """Persist a model chosen in the chat window on the active provider."""
        provider = self.active()
        if provider is None or not model.strip() or model == provider.model:
            return
        try:
            fresh = self.store.get(provider.id)
            if fresh is None:
                raise OSError("Provider disappeared")
            self.store.save(replace(fresh, model=model), active=provider.id)
        except (OSError, ValueError, Rejected):
            self.providers = [replace(p, model=model) if p.id == provider.id else p for p in self.providers]
            self.changed.emit()
        else:
            self.reload()

    def set_temp_key(self, provider_id, key):
        """A key typed but not saved: used for this session only."""
        if key:
            self.temp_keys[provider_id] = key
        else:
            self.temp_keys.pop(provider_id, None)
        self.changed.emit()

    def set_unsaved(self, provider):
        """Keep a provider whose save failed usable for this session."""
        self.unsaved = provider
        self.changed.emit()

    def clear_temp_keys(self):
        self.temp_keys.clear()
        self.unsaved = None

    def set_models(self, provider_id, ids):
        self.models[provider_id] = list(ids)
        self.changed.emit()

    # -------------------------------------------------------------------- limits

    def set_limits(self, *, context_tokens=None, steps=None, session_tokens=None, chat_only=None):
        updates = {}
        for name, value, low, high in (
                ("context_tokens", context_tokens, MIN_CONTEXT, MAX_CONTEXT),
                ("steps", steps, 0, MAX_STEPS),
                ("session_tokens", session_tokens, 0, MAX_SESSION_TOKENS)):
            if value is not None:
                updates[name] = min(max(int(value), low), high)
        if chat_only is not None:
            updates["chat_only"] = bool(chat_only)
        if not updates or all(getattr(self, name) == value for name, value in updates.items()):
            return
        for name, value in updates.items():
            setattr(self, name, value)
            if self._settings is not None:
                self._settings.setValue(f"{_GROUP}/{name}", value)
        self.changed.emit()

    def set_directory(self, path):
        if path != self.directory:
            self.directory = path
            self.changed.emit()

    # -------------------------------------------------------------------- export

    def export_directory(self):
        """Where the last session record was written; empty until one is."""
        if self._settings is None:
            return ""
        value = self._settings.value(f"{_GROUP}/export_dir", "")
        return value if isinstance(value, str) else ""

    def set_export_directory(self, path):
        if self._settings is not None and path:
            self._settings.setValue(f"{_GROUP}/export_dir", path)

    def remaining(self, used):
        """Token budget left for one turn of a session, 0 meaning no limit."""
        return max(0, self.session_tokens - used) if self.session_tokens else 0
