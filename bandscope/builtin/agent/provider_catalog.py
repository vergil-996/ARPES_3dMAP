"""Offline models.dev presets and an explicit, credential-free model refresh.

Provider identities, protocols and destinations are pinned by the bundled
snapshot. A live catalog can update model metadata for this process only.
"""
from __future__ import annotations

import base64
import http.client
import json
import threading
import zlib
from dataclasses import dataclass, field

from .model_capabilities import CapabilityError, normalize_endpoint

_FIRST = {
    "deepseek": ("DeepSeek", "deepseek-flash"),
    "moonshotai-cn": ("月之暗面", "kimi-k3.2-flash"),
    "zhipuai": ("智谱", "glm-5.4"),
    "minimax-cn": ("MiniMax", "MiniMax-M4"),
    "openai": ("OpenAI", "gpt-6.3-astra"),
    "anthropic": ("Anthropic", "claude-sonnet-5-6"),
}
_APIS = {
    "@ai-sdk/openai-compatible": "openai-completions",
    "@ai-sdk/openai": "openai-responses",
    "@ai-sdk/anthropic": "anthropic-messages",
    "@openrouter/ai-sdk-provider": "openai-completions",
}
_OFFICIAL = {
    ("openai", "@ai-sdk/openai"): "https://api.openai.com/v1",
    ("anthropic", "@ai-sdk/anthropic"): "https://api.anthropic.com",
    ("openrouter", "@openrouter/ai-sdk-provider"): "https://openrouter.ai/api/v1",
}
_MAX_BYTES = 20 * 1024 * 1024


@dataclass(frozen=True)
class ModelInfo:
    context_window: int | None
    max_output_tokens: int | None
    vision: bool
    reasoning: bool


@dataclass(frozen=True)
class ProviderPreset:
    id: str
    name: str
    api: str
    endpoint: str
    models: tuple[str, ...]
    _metadata: tuple[ModelInfo, ...] = field(default=(), repr=False)

    def model_info(self, model_id: str) -> ModelInfo | None:
        if not self._metadata or model_id not in self.models:
            return None
        return self._metadata[self.models.index(model_id)]


def _text(value: object, max_len: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= max_len
            and value.isprintable() and value == value.strip())


def _positive(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _model_info(model: dict, api: str, endpoint: str) -> ModelInfo | None:
    if model.get("tool_call") is not True or model.get("status") == "deprecated":
        return None
    modalities = model.get("modalities", {})
    if not isinstance(modalities, dict):
        return None
    inputs, outputs = modalities.get("input", []), modalities.get("output", [])
    if not (isinstance(inputs, list) and "text" in inputs
            and isinstance(outputs, list) and "text" in outputs):
        return None
    # Aggregators can route individual models to a different API or protocol.
    override = model.get("provider", {})
    if not isinstance(override, dict) or override.get("api", endpoint) != endpoint:
        return None
    if "npm" in override and _APIS.get(str(override["npm"])) != api:
        return None
    if "shape" in override and override["shape"] != api.split("-", 1)[1]:
        return None
    limits = model.get("limit", {})
    if not isinstance(limits, dict):
        return None
    return ModelInfo(_positive(limits.get("context")), _positive(limits.get("output")),
                     "image" in inputs, model.get("reasoning") is True)


def _parse_provider(pid: str, raw: dict) -> ProviderPreset | None:
    if raw.get("id", pid) != pid:
        return None
    npm = str(raw.get("npm"))
    api = _APIS.get(npm)
    address = raw.get("api", _OFFICIAL.get((pid, npm)))
    name, default = _FIRST.get(pid, (raw.get("name"), ""))
    if not (api and _text(name, 40) and _text(address, 512) and address.startswith("https://")):
        return None
    if not address.isascii() or any(c in address for c in ("$", "{", "}", "\\")):
        return None
    try:
        endpoint = normalize_endpoint(address)
    except CapabilityError:
        return None
    if api == "anthropic-messages":
        endpoint = endpoint.removesuffix("/v1")
    models = raw.get("models")
    if not isinstance(models, dict):
        return None
    entries = []
    for mid, model in models.items():
        if not _text(mid, 256) or not isinstance(model, dict) or model.get("id", mid) != mid:
            continue
        info = _model_info(model, api, address)
        if info is not None:
            released = str(model.get("release_date", ""))[:10]
            entries.append((mid, info, released, model.get("status") == "beta"))
    if not entries:
        return None
    entries.sort(key=lambda entry: entry[2], reverse=True)
    entries.sort(key=lambda entry: (entry[0] != default, entry[3]))
    return ProviderPreset(pid, name, api, endpoint, tuple(e[0] for e in entries),
                          tuple(e[1] for e in entries))


def _parse_catalog(catalog: dict) -> tuple[ProviderPreset, ...]:
    if not isinstance(catalog, dict):
        raise ValueError("models.dev 返回的目录格式无效。")
    found = {}
    for pid, raw in catalog.items():
        if _text(pid, 128) and isinstance(raw, dict):
            preset = _parse_provider(pid, raw)
            if preset:
                found[pid] = preset
    order = [pid for pid in _FIRST if pid in found]
    order.extend(sorted(found.keys() - _FIRST.keys(), key=lambda k: (found[k].name.casefold(), k)))
    unique = {}
    for pid in order:
        unique.setdefault(found[pid].name.casefold(), found[pid])
    return tuple(unique.values())


def _bundled() -> tuple[ProviderPreset, ...]:
    from ._provider_snapshot import SNAPSHOT

    result = []
    for pid, name, api, endpoint, encoded in SNAPSHOT:
        rows = json.loads(zlib.decompress(base64.b64decode(encoded)))
        result.append(ProviderPreset(pid, name, api, endpoint, tuple(row[0] for row in rows),
                                     tuple(ModelInfo(*row[1:]) for row in rows)))
    return tuple(result)


_lock = threading.Lock()
_current: tuple[ProviderPreset, ...] = ()


def presets() -> tuple[ProviderPreset, ...]:
    """No network or disk cache, including on first launch."""
    global _current
    with _lock:
        if not _current:
            _current = _bundled()
        return _current


def get_preset(preset_id: str) -> ProviderPreset | None:
    if not preset_id:
        return None
    return next((p for p in presets() if p.id == preset_id), None)


def _download() -> dict:
    # No auth, user data, cookies or redirects; the host and path are fixed.
    conn = http.client.HTTPSConnection("models.dev", timeout=15)
    try:
        conn.request("GET", "/api.json", headers={"Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise OSError(f"models.dev 返回 HTTP {response.status}。")
        payload = response.read(_MAX_BYTES + 1)
        if len(payload) > _MAX_BYTES:
            raise ValueError("models.dev 目录超过大小限制。")
        return json.loads(payload)
    finally:
        conn.close()


def refresh_catalog() -> tuple[ProviderPreset, ...]:
    """Refresh compatible model lists atomically. Call from a worker thread."""
    global _current
    previous = presets()
    incoming = {p.id: p for p in _parse_catalog(_download())}
    matches = {}
    for saved in previous:
        new = incoming.get(saved.id)
        if new and (saved.endpoint, saved.api, saved.name) == (new.endpoint, new.api, new.name):
            matches[saved.id] = new
    if not matches:
        raise ValueError("models.dev 未返回可用的供应商模型列表。")
    with _lock:
        _current = tuple(matches.get(p.id, p) for p in _current)
        return _current
