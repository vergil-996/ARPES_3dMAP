"""Saved model providers per Windows user, kept in Windows Credential Manager.

Each provider is one generic credential; a small index credential records the
order and the active provider. Nothing is written to QSettings or plain files.
The single profile saved by earlier builds is migrated on first use.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import sys
from ctypes import wintypes
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .deepseek import Settings
from .tools import Rejected

_GENERIC = 1
_LOCAL_MACHINE = 2  # persist across logons for this user on this computer
_NOT_FOUND = 1168
_MAX_BLOB = 2560
_PREFIX = "BandScope/Agent/ModelAPI"
_ID = re.compile(r"[0-9a-f]{16}")
_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,40}")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_KNOWN = {"api.deepseek.com": "DeepSeek", "api.openai.com": "OpenAI", "openrouter.ai": "OpenRouter"}


class _Credential(ctypes.Structure):
    """CREDENTIALW (wincred.h)."""

    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.c_void_p),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def _api():
    if sys.platform != "win32":
        raise OSError("Windows Credential Manager unavailable")
    api = ctypes.WinDLL("advapi32", use_last_error=True)
    pointer = ctypes.POINTER(_Credential)
    api.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                              ctypes.POINTER(pointer))
    api.CredWriteW.argtypes = (pointer, wintypes.DWORD)
    api.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
    api.CredFree.argtypes = (ctypes.c_void_p,)
    api.CredFree.restype = None
    return api


def _read(api, target):
    """Parsed JSON object stored under target, or None when it does not exist."""
    pointer = ctypes.POINTER(_Credential)()
    if not api.CredReadW(target, _GENERIC, 0, ctypes.byref(pointer)):
        error = ctypes.get_last_error()
        if error == _NOT_FOUND:
            return None
        raise ctypes.WinError(error)
    try:
        record = pointer.contents
        if not record.CredentialBlob or not 0 < record.CredentialBlobSize <= _MAX_BLOB:
            raise ValueError()
        data = json.loads(ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (ValueError, RecursionError):
        raise OSError("Invalid saved credential") from None
    finally:
        api.CredFree(pointer)


def _write(api, target, data):
    blob = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if len(blob) > _MAX_BLOB:
        raise Rejected("profile_too_large")
    buf = ctypes.create_string_buffer(blob)
    record = _Credential(Type=_GENERIC, TargetName=target, UserName="BandScope",
                         CredentialBlobSize=len(blob), CredentialBlob=ctypes.addressof(buf),
                         Persist=_LOCAL_MACHINE)
    try:
        if not api.CredWriteW(ctypes.byref(record), 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        ctypes.memset(buf, 0, len(blob))


def _delete(api, target):
    if not api.CredDeleteW(target, _GENERIC, 0):
        error = ctypes.get_last_error()
        if error != _NOT_FOUND:
            raise ctypes.WinError(error)


@dataclass(frozen=True)
class Provider:
    """One saved service: display name, address, model and its own key."""

    id: str
    name: str
    endpoint: str
    model: str
    key: str = field(repr=False, default="")
    api: str = "openai-completions"
    preset_id: str = ""

    def settings(self):
        if not isinstance(self.preset_id, str) or (self.preset_id and (
                not self.preset_id.isprintable() or len(self.preset_id) > 128)):
            raise Rejected("invalid_provider")
        return Settings(self.key, self.endpoint, self.model, api=self.api)


def _validate(provider):
    if not _ID.fullmatch(provider.id):
        raise ValueError("Invalid provider id")
    if not _NAME.fullmatch(provider.name.strip()):
        raise Rejected("invalid_provider")
    settings = provider.settings()
    settings.url()
    if settings.key and (not settings.key.isascii() or not settings.key.isprintable()):
        raise Rejected("invalid_key")
    if not settings.key and urlsplit(settings.endpoint).hostname not in _LOCAL_HOSTS:
        raise Rejected("missing_key")


def _provider(data, provider_id):
    # Old records remain custom Chat Completions connections. Never infer a new
    # protocol or destination for an existing key from the provider name.
    required = {"name", "endpoint", "model", "key"}
    if (set(data) not in (required, required | {"api", "preset_id"}) or not _ID.fullmatch(provider_id)
            or not all(isinstance(value, str) for value in data.values())):
        raise ValueError()
    provider = Provider(provider_id, data["name"].strip(), data["endpoint"], data["model"], data["key"],
                        data.get("api", "openai-completions"), data.get("preset_id", ""))
    provider.settings().url()
    return provider


def _record(provider):
    record = {"name": provider.name.strip(), "endpoint": provider.endpoint,
              "model": provider.model, "key": provider.key}
    if provider.preset_id or provider.api != "openai-completions":
        record.update(api=provider.api, preset_id=provider.preset_id)
    return record


def default_name(endpoint):
    """A short display name for an address the user did not name."""
    host = urlsplit(endpoint).hostname or ""
    if host in _KNOWN:
        return _KNOWN[host]
    if host in _LOCAL_HOSTS:
        return "本机服务"
    return (host[4:] if host.startswith("api.") else host)[:40] or "模型服务"


class ProviderStore:
    """Several saved services per Windows user, one credential each plus an index."""

    def __init__(self, prefix=None):
        self.prefix = prefix or os.environ.get("BANDSCOPE_AGENT_CREDENTIAL_PREFIX") or _PREFIX
        self.index_target = self.prefix + "/v2/index"
        self.legacy_target = self.prefix + "/v1"

    @staticmethod
    def new_id():
        return secrets.token_hex(8)

    def _target(self, provider_id):
        if not _ID.fullmatch(provider_id):
            raise ValueError("Invalid provider id")
        return f"{self.prefix}/v2/{provider_id}"

    def _index(self, api):
        data = _read(api, self.index_target)
        if data is None:
            return self._migrate(api)
        order, active = data.get("order"), data.get("active")
        if (not isinstance(order, list) or not all(isinstance(i, str) and _ID.fullmatch(i) for i in order)
                or len(set(order)) != len(order) or not (active is None or active in order)):
            raise OSError("Invalid provider index")
        return order, active

    def _migrate(self, api):
        """Import the single profile saved by earlier builds, then retire it."""
        legacy = _read(api, self.legacy_target)
        if legacy is None:
            return [], None
        if (set(legacy) != {"key", "endpoint", "model"}
                or not all(isinstance(value, str) and value for value in legacy.values())):
            raise OSError("Invalid saved profile")
        provider = Provider(self.new_id(), default_name(legacy["endpoint"]), legacy["endpoint"],
                           legacy["model"], legacy["key"])
        try:
            _validate(provider)
        except Rejected:
            raise OSError("Invalid saved profile") from None
        _write(api, self._target(provider.id), _record(provider))
        _write(api, self.index_target, {"order": [provider.id], "active": provider.id})
        _delete(api, self.legacy_target)
        return [provider.id], provider.id

    def list(self):
        """(providers in saved order, active id). Unreadable entries are skipped."""
        api = _api()
        order, active = self._index(api)
        providers = []
        for provider_id in order:
            try:
                data = _read(api, self._target(provider_id))
                if data is not None:
                    providers.append(_provider(data, provider_id))
            except (OSError, ValueError, Rejected):
                continue
        ids = {provider.id for provider in providers}
        return providers, (active if active in ids else (providers[0].id if providers else None))

    def get(self, provider_id):
        api = _api()
        data = _read(api, self._target(provider_id))
        return _provider(data, provider_id) if data is not None else None

    def save(self, provider, *, active=None):
        """Write one provider, then the index. A new provider becomes active when none is."""
        _validate(provider)
        api = _api()
        order, current = self._index(api)
        if provider.id not in order:
            order.append(provider.id)
        if active is None:
            active = current if current in order else order[0]
        if active not in order:
            raise ValueError("Unknown provider id")
        _write(api, self._target(provider.id), _record(provider))
        _write(api, self.index_target, {"order": order, "active": active})

    def set_active(self, provider_id):
        api = _api()
        order, _ = self._index(api)
        if provider_id not in order:
            raise ValueError("Unknown provider id")
        _write(api, self.index_target, {"order": order, "active": provider_id})

    def delete(self, provider_id):
        api = _api()
        order, active = self._index(api)
        if provider_id not in order:
            return
        _delete(api, self._target(provider_id))
        order.remove(provider_id)
        if active == provider_id:
            active = order[0] if order else None
        _write(api, self.index_target, {"order": order, "active": active})
