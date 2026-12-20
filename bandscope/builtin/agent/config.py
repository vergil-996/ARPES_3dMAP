# -*- coding: utf-8 -*-
"""Agent 配置：多提供商（Windows 凭据管理器）、模型能力、上下文/步数/Token 限额与导出目录。

默认值按旧 `bandscope/ui/agent_config.py` 原样保留：上下文窗口 1,000,000、
单次输出 8192（在 deepseek.py）、最大步数 500、会话 Token 上限 100,000,000。
本模块不导入 Qt，方便纯逻辑单测；界面通过回调监听变化。
"""
from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import Any, Callable, Dict, List, Optional

from .credentials import ProviderStore
from .deepseek import DEFAULT_CONTEXT, MAX_CONTEXT, MIN_CONTEXT, Settings, list_models
from .model_capabilities import (
    CapabilityError,
    CapabilityStore,
    EFFORT_LEVELS,
    ModelCapabilities,
    is_local_endpoint,
    normalize_endpoint,
    resolve_capabilities,
    validate_endpoint,
)
from .tools import Rejected

MAX_STEPS = 500
MAX_SESSION_TOKENS = 100_000_000
GROUP = "agent"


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
    """Providers from Credential Manager, capabilities & limits from app settings."""

    def __init__(self, settings: Any = None, store: Any = None, sessions: Any = None,
                 skill_store: Any = None) -> None:
        self._settings = settings
        self.store = store if store is not None else ProviderStore()
        self.sessions = sessions
        self.skill_store = skill_store
        self.capability_store = CapabilityStore(settings)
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
        self.credential_generation = 0
        self.capability_generation = 0
        self._provider_cred_gen: Dict[str, int] = {}
        self._provider_cap_gen: Dict[str, int] = {}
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

    def _is_saved_provider(self, provider_id: str) -> bool:
        return bool(provider_id) and any(p.id == provider_id for p in self.providers)

    def recipient_key(self, provider: Any = None) -> str:
        """Non-sensitive digest identifying ``(provider_id, canonical_endpoint)``."""
        target = provider if provider is not None else self.current()
        if target is None:
            return ""
        try:
            canon = normalize_endpoint(str(getattr(target, "endpoint", "") or ""))
        except Rejected:
            return ""
        pid = str(getattr(target, "id", "") or "")
        raw = f"{pid}\n{canon}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def has_model_service(self) -> bool:
        """仅检查已加载的配置。发送时才重新读取凭据，避免每次重绘都访问凭据库。"""
        provider = self.current()
        if provider is None:
            return False
        key = provider.key or self.temp_keys.get(provider.id, "")
        try:
            validate_endpoint(provider.endpoint)
            if not key and not is_local_endpoint(provider.endpoint):
                return False
            Settings(key, provider.endpoint, provider.model).url()
        except (Rejected, ValueError):
            return False
        return True

    # ------------------------------------------------------------------ capabilities
    def capabilities(self, provider: Any = None, model: Optional[str] = None) -> ModelCapabilities:
        """Resolve effective capabilities for the given (or current) provider/model."""
        target = provider if provider is not None else self.current()
        if target is None:
            return resolve_capabilities("", "https://api.deepseek.com", "deepseek-flash",
                                        user_context=self.context_tokens)
        endpoint = str(getattr(target, "endpoint", "") or "")
        model_id = str(model if model is not None else getattr(target, "model", "") or "").strip()
        pid = str(getattr(target, "id", "") or "")
        return self.capability_store.resolve(
            pid, endpoint, model_id, user_context=self.context_tokens,
        )

    def capability_override(self, provider_id: str, endpoint: str, model: str) -> Optional[Dict[str, Any]]:
        try:
            return self.capability_store.get_override(provider_id, endpoint, model)
        except Rejected:
            return None

    def capability_error(self, provider_id: str, endpoint: str, model: str) -> Optional[str]:
        try:
            self.capability_store.resolve(
                provider_id, endpoint, model, user_context=self.context_tokens,
            )
            return None
        except CapabilityError as exc:
            return exc.message or str(exc.code)
        except Rejected as exc:
            details = getattr(exc, "details", None) or {}
            return str(details.get("message") or exc.code)

    def _bump_cred(self, provider_id: str) -> None:
        self.credential_generation += 1
        pid = str(provider_id or "")
        if pid:
            self._provider_cred_gen[pid] = self._provider_cred_gen.get(pid, 0) + 1

    def _bump_cap(self, provider_id: str) -> None:
        self.capability_generation += 1
        pid = str(provider_id or "")
        if pid:
            self._provider_cap_gen[pid] = self._provider_cap_gen.get(pid, 0) + 1

    def provider_credential_generation(self, provider_id: str) -> int:
        return self._provider_cred_gen.get(str(provider_id or ""), 0)

    def provider_capability_generation(self, provider_id: str) -> int:
        return self._provider_cap_gen.get(str(provider_id or ""), 0)

    def save_capability(
        self,
        provider_id: str,
        endpoint: str,
        model: str,
        preset: str,
        fields: Optional[Dict[str, Any]] = None,
    ) -> ModelCapabilities:
        persist = self._is_saved_provider(provider_id)
        caps = self.capability_store.save_override(
            provider_id, endpoint, model, preset, fields,
            persist=persist, user_context=self.context_tokens,
        )
        self._bump_cap(provider_id)
        self._emit()
        return caps

    def reset_capability(self, provider_id: str, endpoint: str, model: str) -> bool:
        removed = self.capability_store.reset_override(provider_id, endpoint, model)
        if removed:
            self._bump_cap(provider_id)
            self._emit()
        return removed

    def reset_corrupted_capabilities(self) -> None:
        self.capability_store.reset_corrupted_store()
        self.capability_generation += 1
        for pid in list(self._provider_cap_gen):
            self._provider_cap_gen[pid] += 1
        self._emit()

    def effective_context(self, provider: Any = None, model: Optional[str] = None) -> int:
        try:
            caps = self.capabilities(provider, model)
        except Rejected:
            return int(self.context_tokens)
        return int(caps.effective_context(self.context_tokens))

    def effective_effort(self, provider: Any = None, model: Optional[str] = None) -> Optional[str]:
        try:
            caps = self.capabilities(provider, model)
        except Rejected:
            return None
        return caps.resolve_effort(self.effort)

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
        validate_endpoint(provider.endpoint)
        key = provider.key or self.temp_keys.get(provider.id, "")
        if not key and not is_local_endpoint(provider.endpoint):
            raise Rejected("missing_key", field="key", message="请填写 API 密钥。")
        caps = self.capability_store.resolve(
            provider.id, provider.endpoint, provider.model,
            user_context=self.context_tokens,
        )
        settings = Settings(
            key,
            provider.endpoint,
            provider.model,
            capabilities=caps,
            provider_id=provider.id,
            credential_generation=self.provider_credential_generation(provider.id),
            capability_generation=self.provider_capability_generation(provider.id),
        )
        settings.url()
        return settings

    @staticmethod
    def _safe_canonical(endpoint: str) -> str:
        try:
            return normalize_endpoint(endpoint)
        except Rejected:
            return str(endpoint or "").strip().rstrip("/")

    def save(self, provider: Any, *, active: Optional[str] = None) -> None:
        validate_endpoint(provider.endpoint)
        if not getattr(provider, "key", "") and not is_local_endpoint(provider.endpoint):
            raise Rejected("missing_key", field="key", message="远程服务必须填写 API 密钥。")
        previous = next((p for p in self.providers if p.id == provider.id), None)
        old_canon = self._safe_canonical(previous.endpoint) if previous is not None else None
        new_canon = self._safe_canonical(provider.endpoint)
        endpoint_changed = previous is not None and old_canon != new_canon
        key_changed = previous is not None and previous.key != provider.key
        self.store.save(provider, active=active)
        if endpoint_changed or key_changed or provider.id in self.temp_keys:
            self.temp_keys.pop(provider.id, None)
        self.unsaved = None
        if previous is None or endpoint_changed or key_changed:
            self.models.pop(provider.id, None)
            self._bump_cred(provider.id)
        elif active is not None and active != self.active_id:
            self._bump_cred(active)
        self.reload()

    def delete(self, provider_id: str) -> None:
        self.store.delete(provider_id)
        self.temp_keys.pop(provider_id, None)
        self.models.pop(provider_id, None)
        self.capability_store.delete_provider(provider_id)
        self._bump_cred(provider_id)
        self._bump_cap(provider_id)
        self.reload()

    def set_active(self, provider_id: str) -> None:
        if provider_id == self.active_id or not any(p.id == provider_id for p in self.providers):
            return
        old = self.active_id
        self.store.set_active(provider_id)
        if old:
            self._bump_cred(old)
        self._bump_cred(provider_id)
        self.reload()

    def set_model(self, model: str) -> None:
        provider = self.active()
        if provider is None and self.unsaved is not None and model.strip() and model != self.unsaved.model:
            self.set_unsaved(replace(self.unsaved, model=model))
            return
        if provider is None or not str(model or "").strip() or model == provider.model:
            return
        self._bump_cap(provider.id)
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
        old = self.temp_keys.get(provider_id, "")
        if key:
            self.temp_keys[provider_id] = key
        else:
            self.temp_keys.pop(provider_id, None)
        if old != (key or ""):
            self._bump_cred(provider_id)
        self._emit()

    def set_unsaved(self, provider: Any) -> None:
        old_id = getattr(self.unsaved, "id", "") if self.unsaved is not None else ""
        self.unsaved = provider
        if old_id:
            self._bump_cred(old_id)
        new_id = getattr(provider, "id", "") if provider is not None else ""
        if new_id:
            self._bump_cred(new_id)
        self._emit()

    def clear_temp_keys(self) -> None:
        pids = set(self.temp_keys.keys())
        if self.unsaved is not None:
            pids.add(str(getattr(self.unsaved, "id", "") or ""))
        self.temp_keys.clear()
        self.unsaved = None
        self.capability_store.clear_memory()
        for pid in pids:
            self._bump_cred(pid)
        self.credential_generation += 1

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
        """Validate and persist the thinking effort preference; never overwrites on missing level."""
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
