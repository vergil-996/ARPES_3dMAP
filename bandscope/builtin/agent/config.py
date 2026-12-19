# -*- coding: utf-8 -*-
"""Agent 配置：多提供商（Windows 凭据管理器）、上下文/步数/Token 限额与导出目录。

默认值按旧 `bandscope/ui/agent_config.py` 原样保留：上下文窗口 1,000,000、
单次输出 8192（在 deepseek.py）、最大步数 500、会话 Token 上限 100,000,000。
本模块不导入 Qt，方便纯逻辑单测；界面通过回调监听变化。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

from .credentials import ProviderStore
from .deepseek import DEFAULT_CONTEXT, MAX_CONTEXT, MIN_CONTEXT, Settings, list_models
from .tools import Rejected

MAX_STEPS = 500
MAX_SESSION_TOKENS = 100_000_000
GROUP = "agent"
EFFORT_LEVELS = ("off", "low", "medium", "high", "xhigh", "max")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _read_setting(settings: Any, key: str, default: Any) -> Any:
    if settings is None:
        return default
    try:
        getter = getattr(settings, "get", None)
        if callable(getter) and not hasattr(settings, "value"):
            return getter(f"{GROUP}/{key}", default)
        getter = getattr(settings, "value", None)
        if callable(getter):
            return getter(f"{GROUP}/{key}", default)
    except Exception:
        return default
    return default


def _write_setting(settings: Any, key: str, value: Any) -> None:
    if settings is None:
        return
    try:
        setter = getattr(settings, "set", None)
        if callable(setter) and not hasattr(settings, "setValue"):
            setter(f"{GROUP}/{key}", value)
            return
        setter = getattr(settings, "setValue", None)
        if callable(setter):
            setter(f"{GROUP}/{key}", value)
    except Exception:
        pass


def _int_setting(settings: Any, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(_read_setting(settings, key, default))
    except (TypeError, ValueError):
        return default
    return min(max(value, low), high)


class AgentConfig:
    """Providers from Credential Manager, limits from app settings, grants per window."""

    def __init__(self, settings: Any = None, store: Any = None, sessions: Any = None,
                 skill_store: Any = None) -> None:
        self._settings = settings
        self.store = store if store is not None else ProviderStore()
        self.sessions = sessions
        self.skill_store = skill_store
        stored_effort = _read_setting(settings, "effort", "max")
        self.effort = stored_effort if stored_effort in EFFORT_LEVELS else "max"
        self.providers: List[Any] = []
        self.active_id: Optional[str] = None
        self.unavailable = False
        self.models: Dict[str, List[str]] = {}
        self.model_fetcher = list_models
        self.temp_keys: Dict[str, str] = {}
        self.unsaved: Any = None
        self.directory: Optional[str] = None
        self.context_tokens = DEFAULT_CONTEXT
        self.steps = 0
        self.session_tokens = 0
        self.chat_only = False
        self._loaded = False
        self._listeners: List[Callable[[], None]] = []
        if settings is not None:
            self.context_tokens = _int_setting(settings, "context_tokens", DEFAULT_CONTEXT, MIN_CONTEXT, MAX_CONTEXT)
            self.steps = _int_setting(settings, "steps", 0, 0, MAX_STEPS)
            self.session_tokens = _int_setting(settings, "session_tokens", 0, 0, MAX_SESSION_TOKENS)
            self.chat_only = _read_setting(settings, "chat_only", False) in (True, "true", "1", 1)

    # ------------------------------------------------------------------ 监听
    def add_listener(self, callback: Callable[[], None]) -> None:
        if callable(callback) and callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[], None]) -> None:
        if callback in self._listeners:
            self._listeners.remove(callback)

    def _emit(self) -> None:
        for callback in list(self._listeners):
            try:
                callback()
            except Exception:
                pass

    # ------------------------------------------------------------------ providers
    def reload(self, emit: bool = True) -> None:
        try:
            self.providers, self.active_id = self.store.list()
            self.unavailable = False
        except (OSError, ValueError):
            self.providers, self.active_id, self.unavailable = [], None, True
        self._loaded = True
        if emit:
            self._emit()

    def ensure_loaded(self) -> None:
        if not self._loaded:
            self.reload()

    def active(self) -> Any:
        if self.active_id is None:
            return None
        return next((provider for provider in self.providers if provider.id == self.active_id), None)

    def current(self) -> Any:
        return self.active() or self.unsaved

    def has_model_service(self) -> bool:
        """仅检查已加载的配置。发送时才重新读取凭据，避免每次重绘都访问凭据库。"""
        provider = self.current()
        if provider is None:
            return False
        key = provider.key or self.temp_keys.get(provider.id, "")
        try:
            if not key and urlsplit(provider.endpoint).hostname not in _LOCAL_HOSTS:
                return False
            Settings(key, provider.endpoint, provider.model).url()
        except (Rejected, ValueError):
            return False
        return True

    def settings(self) -> Settings:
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

    def save(self, provider: Any, *, active: Optional[str] = None) -> None:
        previous = next((p for p in self.providers if p.id == provider.id), None)
        self.store.save(provider, active=active)
        self.temp_keys.pop(provider.id, None)
        self.unsaved = None
        if previous is None or previous.endpoint != provider.endpoint or previous.key != provider.key:
            self.models.pop(provider.id, None)
        self.reload()

    def delete(self, provider_id: str) -> None:
        self.store.delete(provider_id)
        self.temp_keys.pop(provider_id, None)
        self.models.pop(provider_id, None)
        self.reload()

    def set_active(self, provider_id: str) -> None:
        if provider_id == self.active_id or not any(p.id == provider_id for p in self.providers):
            return
        self.store.set_active(provider_id)
        self.reload()

    def set_model(self, model: str) -> None:
        provider = self.active()
        if provider is None and self.unsaved is not None and model.strip() and model != self.unsaved.model:
            self.set_unsaved(replace(self.unsaved, model=model))
            return
        if provider is None or not str(model or "").strip() or model == provider.model:
            return
        try:
            fresh = self.store.get(provider.id)
            if fresh is None:
                raise OSError("Provider disappeared")
            self.store.save(replace(fresh, model=model), active=provider.id)
        except (OSError, ValueError, Rejected):
            self.providers = [replace(p, model=model) if p.id == provider.id else p for p in self.providers]
            self._emit()
        else:
            self.reload()

    def set_temp_key(self, provider_id: str, key: str) -> None:
        if key:
            self.temp_keys[provider_id] = key
        else:
            self.temp_keys.pop(provider_id, None)
        self._emit()

    def set_unsaved(self, provider: Any) -> None:
        self.unsaved = provider
        self._emit()

    def clear_temp_keys(self) -> None:
        self.temp_keys.clear()
        self.unsaved = None

    def set_models(self, provider_id: str, ids: Any) -> None:
        self.models[provider_id] = list(ids)
        self._emit()

    # ------------------------------------------------------------------ limits
    def set_limits(self, *, context_tokens: Any = None, steps: Any = None,
                   session_tokens: Any = None, chat_only: Any = None) -> None:
        updates: Dict[str, Any] = {}
        for name, value, low, high in (
            ("context_tokens", context_tokens, MIN_CONTEXT, MAX_CONTEXT),
            ("steps", steps, 0, MAX_STEPS),
            ("session_tokens", session_tokens, 0, MAX_SESSION_TOKENS),
        ):
            if value is not None:
                updates[name] = min(max(int(value), low), high)
        if chat_only is not None:
            updates["chat_only"] = bool(chat_only)
        if not updates or all(getattr(self, name) == value for name, value in updates.items()):
            return
        for name, value in updates.items():
            setattr(self, name, value)
            _write_setting(self._settings, name, value)
        self._emit()

    def set_effort(self, effort: Any) -> str:
        """Validate and persist the thinking effort; invalid values keep the current one."""
        value = str(effort or "").strip()
        if value not in EFFORT_LEVELS:
            return self.effort
        if value != self.effort:
            self.effort = value
            _write_setting(self._settings, "effort", value)
            self._emit()
        return self.effort

    def set_directory(self, path: Any) -> None:
        if path != self.directory:
            self.directory = path
            self._emit()

    # ------------------------------------------------------------------ export
    def export_directory(self) -> str:
        value = _read_setting(self._settings, "export_dir", "")
        return value if isinstance(value, str) else ""

    def set_export_directory(self, path: Any) -> None:
        if self._settings is not None and path:
            _write_setting(self._settings, "export_dir", path)

    def remaining(self, used: int) -> int:
        return max(0, self.session_tokens - used) if self.session_tokens else 0


__all__ = ["AgentConfig", "MAX_STEPS", "MAX_SESSION_TOKENS", "GROUP", "EFFORT_LEVELS"]
