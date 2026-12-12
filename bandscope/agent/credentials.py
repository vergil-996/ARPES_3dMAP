"""One saved API profile per Windows user, separate from QSettings and MCP."""
from __future__ import annotations

import ctypes
import json
import sys
from ctypes import wintypes

from bandscope.agent.deepseek import Settings
from bandscope.agent.tools import Rejected

_GENERIC = 1
_LOCAL_MACHINE = 2  # persist across logons for this user on this computer
_NOT_FOUND = 1168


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


class ProfileStore:
    """Store the service address and key atomically to prevent cross-service reuse."""

    def __init__(self, target="BandScope/Agent/ModelAPI/v1"):
        self.target = target

    def load(self) -> Settings | None:
        api = _api()
        pointer = ctypes.POINTER(_Credential)()
        if not api.CredReadW(self.target, _GENERIC, 0, ctypes.byref(pointer)):
            error = ctypes.get_last_error()
            if error == _NOT_FOUND:
                return None
            raise ctypes.WinError(error)
        try:
            record = pointer.contents
            if not record.CredentialBlob or not 0 < record.CredentialBlobSize <= 2560:
                raise ValueError()
            blob = ctypes.string_at(record.CredentialBlob, record.CredentialBlobSize)
            data = json.loads(blob.decode("utf-8"))
            if (not isinstance(data, dict) or set(data) != {"key", "endpoint", "model"}
                    or not all(isinstance(s, str) and s for s in data.values())):
                raise ValueError()
            settings = Settings(**data)
            settings.url()
            return settings
        except (ValueError, Rejected, RecursionError):
            raise OSError("Invalid saved profile") from None
        finally:
            api.CredFree(pointer)

    def save(self, settings: Settings):
        settings.url()
        if not settings.key.strip() or not settings.key.isascii() or not settings.key.isprintable():
            raise Rejected("invalid_key")
        data = {"endpoint": settings.endpoint, "model": settings.model, "key": settings.key}
        blob = json.dumps(data, ensure_ascii=False).encode("utf-8")
        if len(blob) > 2560:
            raise Rejected("profile_too_large")
        api = _api()
        buf = ctypes.create_string_buffer(blob)
        record = _Credential(Type=_GENERIC, TargetName=self.target, UserName="BandScope",
                             CredentialBlobSize=len(blob), CredentialBlob=ctypes.addressof(buf),
                             Persist=_LOCAL_MACHINE)
        try:
            if not api.CredWriteW(ctypes.byref(record), 0):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            ctypes.memset(buf, 0, len(blob))

    def delete(self):
        api = _api()
        if not api.CredDeleteW(self.target, _GENERIC, 0):
            error = ctypes.get_last_error()
            if error != _NOT_FOUND:
                raise ctypes.WinError(error)
