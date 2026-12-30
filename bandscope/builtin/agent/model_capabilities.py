# -*- coding: utf-8 -*-
"""Model capability presets, strict validation, and non-sensitive override storage.

Pure Python (no Qt, no network, no credentials).  All UI controls, system prompt
assembly, API transports, tool gating, and session records read the
same immutable ``ModelCapabilities`` snapshot resolved here.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, FrozenSet, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from .tools import Rejected

if TYPE_CHECKING:
    from .provider_catalog import ModelInfo

SETTINGS_KEY = "model_capabilities_v1"
SCHEMA_VERSION = 1

SUPPORTED_APIS = ("openai-completions", "openai-responses", "anthropic-messages")
DEEPSEEK_HOST = "api.deepseek.com"
DEEPSEEK_DEFAULT_MODEL = "deepseek-flash"
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

DEFAULT_CONTEXT = 1_000_000
MIN_CONTEXT = 8_000
MAX_CONTEXT = 10_000_000
MIN_OUTPUT_TOKENS = 256
MAX_OUTPUT_TOKENS = 8_192

EFFORT_LEVELS = ("off", "low", "medium", "high", "xhigh", "max")
_EFFORT_SET = frozenset(EFFORT_LEVELS)

PRESETS = ("auto", "deepseek", "generic", "openai", "text_only")
CONCRETE_PRESETS = ("deepseek", "generic", "openai", "text_only")
IMAGE_ROLES = ("tool", "user")
REASONING_FORMATS = ("omit", "effort", "deepseek")
RESPONSE_MODES = ("sse", "json")
OUTPUT_FIELDS = ("max_tokens", "max_completion_tokens")
RETRY_COUNTS = (0, 1, 2)

OVERRIDE_FIELDS = (
    "tool_calling",
    "vision",
    "image_role",
    "reasoning_format",
    "effort_levels",
    "response_mode",
    "stream_usage",
    "output_field",
    "context_window",
    "max_output_tokens",
    "max_retries",
)
_OVERRIDE_FIELD_SET = frozenset(OVERRIDE_FIELDS)

PRESET_LABELS = {
    "auto": "自动（按地址匹配默认）",
    "deepseek": "DeepSeek 兼容",
    "generic": "通用 OpenAI 兼容",
    "openai": "OpenAI Chat Completions",
    "text_only": "纯文字（无工具）",
}

_TERMINAL_PATHS = ("/chat/completions", "/responses", "/messages", "/models")


class CapabilityError(Rejected):
    """Raised when an endpoint or model capability configuration is invalid."""

    def __init__(self, code: str, *, field: str = "", message: str = "", **details: Any) -> None:
        if field:
            details["field"] = field
        if message:
            details["message"] = message
        super().__init__(code, **details)
        self.field = field
        self.message = message or code


def _format_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def validate_endpoint(endpoint: str) -> Any:
    """Validate a model service base URL and return ``urlsplit`` result.

    Rules:
    - HTTPS for remote hosts; HTTP only for loopback (localhost / 127.0.0.1 / ::1).
    - No userinfo, query string, or fragment.
    - Base URL must not include terminal resource paths.
    - Preserves custom path prefixes and their case.
    """
    if not isinstance(endpoint, str):
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址必须是字符串。")
    raw = endpoint.strip()
    if not raw:
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址不能为空。")
    try:
        parsed = urlsplit(raw)
        port = parsed.port  # validates numeric range 0..65535
    except ValueError as exc:
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址格式无效。") from exc
    if parsed.username is not None or parsed.password is not None:
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址不能包含用户信息。")
    if parsed.query or parsed.fragment:
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址不能包含查询参数或片段。")
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址缺少主机名。")
    if scheme == "https":
        pass
    elif scheme == "http" and host in LOCAL_HOSTS:
        pass
    else:
        raise CapabilityError(
            "invalid_service", field="endpoint",
            message="远程服务必须使用 HTTPS，仅本机回环地址允许 HTTP。",
        )
    if port is not None and not (1 <= port <= 65535):
        raise CapabilityError("invalid_service", field="endpoint", message="接口端口无效。")
    path = parsed.path or ""
    stripped_path = path.rstrip("/")
    lowered_path = stripped_path.lower()
    for suffix in _TERMINAL_PATHS:
        if lowered_path.endswith(suffix):
            raise CapabilityError(
                "invalid_service", field="endpoint",
                message=f"接口地址应填写基地址，不要包含终端路径 {suffix}。",
            )
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise CapabilityError("invalid_service", field="endpoint", message="接口地址包含非法字符。")
    return parsed


def normalize_endpoint(endpoint: str) -> str:
    """Canonicalize scheme/host case, default port, and trailing slashes.

    Path prefix and its case are preserved strictly (e.g. ``/lab-A/v1`` != ``/lab-a/v1``).
    """
    parsed = validate_endpoint(endpoint)
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    port_part = f":{port}" if port is not None and port != default_port else ""
    path = (parsed.path or "").rstrip("/")
    return f"{scheme}://{_format_host(host)}{port_part}{path}"


def is_official_deepseek(endpoint: str) -> bool:
    """True only for HTTPS ``api.deepseek.com`` on its default port (443)."""
    try:
        parsed = validate_endpoint(endpoint)
    except Rejected:
        return False
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    return scheme == "https" and host == DEEPSEEK_HOST and port in (None, 443)


def is_minimax_m4(endpoint: str, model: str) -> bool:
    """Only match the official OpenAI-compatible M4 endpoint, never a lookalike proxy."""
    if model != "MiniMax-M4":
        return False
    try:
        return normalize_endpoint(endpoint) in ("https://api.minimax.cn/v1", "https://api.minimax.io/v1")
    except Rejected:
        return False


def is_local_endpoint(endpoint: str) -> bool:
    try:
        host = (urlsplit(str(endpoint or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in LOCAL_HOSTS


def recipient_id(provider_id: str, endpoint: str) -> Tuple[str, str]:
    """Recipient identity: ``(provider_id, canonical_base_url)``."""
    return (str(provider_id or ""), normalize_endpoint(endpoint))


def recipient_digest(provider_id: str, endpoint: str, api: str = "openai-completions") -> str:
    """Separate wire protocols while preserving existing Chat session keys."""
    pid, canon = recipient_id(provider_id, endpoint)
    suffix = "" if api == "openai-completions" else f"\n{api}"
    return hashlib.sha256(f"{pid}\n{canon}{suffix}".encode("utf-8")).hexdigest()[:24]


def provider_digest(provider_id: str) -> str:
    return hashlib.sha256(f"provider:{provider_id}".encode("utf-8")).hexdigest()[:24]


def scope_key(provider_id: str, endpoint: str, model: str, api: str = "openai-completions") -> str:
    """Stable model capability key preserving existing Chat overrides."""
    canon = normalize_endpoint(endpoint)
    model_id = str(model or "").strip()
    parts = [str(provider_id or ""), canon, model_id]
    if api != "openai-completions":
        parts.append(api)
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:32]


def _is_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class ModelCapabilities:
    """Immutable effective capability snapshot for one provider/endpoint/model."""

    preset: str = "generic"
    preset_source: str = "auto"  # "auto" | "preset" | "override"
    requested_preset: str = "auto"
    tool_calling: bool = True
    vision: bool = False
    image_role: str = "tool"
    reasoning_format: str = "omit"
    effort_levels: Tuple[str, ...] = ()
    response_mode: str = "sse"
    stream_usage: bool = True
    output_field: str = "max_tokens"
    context_window: Optional[int] = None
    max_output_tokens: Optional[int] = None
    max_retries: int = 2
    overridden_fields: FrozenSet[str] = frozenset()
    tested_status: str = "untested"
    # Ephemeral for the current tool chain only. Never persisted in overrides or summaries.
    replay_tool_reasoning: bool = False

    def effective_context(self, user_context: int) -> int:
        base = int(user_context)
        if self.context_window is not None:
            return min(base, int(self.context_window))
        return base

    def effective_max_output(self, limit: int = MAX_OUTPUT_TOKENS) -> int:
        base = int(limit)
        if self.max_output_tokens is not None:
            return min(base, int(self.max_output_tokens))
        return base

    def resolve_effort(self, preference: Optional[str]) -> Optional[str]:
        """Return the effort value to send, or ``None`` for service default (omit)."""
        if self.reasoning_format == "omit" or not self.effort_levels:
            return None
        value = str(preference or "").strip()
        if value in self.effort_levels:
            return value
        return None

    def supports_effort(self) -> bool:
        return self.reasoning_format != "omit" and bool(self.effort_levels)

    def has_custom_config(self) -> bool:
        return self.preset_source != "auto" or bool(self.overridden_fields)

    def summary_dict(self) -> Dict[str, Any]:
        """Safe non-sensitive summary for session records and exports."""
        return {
            "preset": self.preset,
            "preset_source": self.preset_source,
            "tool_calling": self.tool_calling,
            "vision": self.vision,
            "image_role": self.image_role if self.vision else "",
            "reasoning_format": self.reasoning_format,
            "effort_levels": list(self.effort_levels),
            "response_mode": self.response_mode,
            "stream_usage": self.stream_usage,
            "output_field": self.output_field,
            "context_window": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "max_retries": self.max_retries,
            "overridden_fields": sorted(self.overridden_fields),
            "tested_status": self.tested_status,
        }

    def describe_source(self) -> str:
        if self.preset_source == "override":
            return "手动覆盖（未实测）"
        if self.preset_source == "preset":
            return f"预设：{PRESET_LABELS.get(self.preset, self.preset)}（未实测）"
        return f"自动预设：{PRESET_LABELS.get(self.preset, self.preset)}（未实测）"


def _preset_defaults(preset: str, endpoint: str, model: str, *, auto_matched: bool) -> ModelCapabilities:
    model_id = str(model or "").strip()
    if preset == "deepseek":
        default_vision = bool(auto_matched and is_official_deepseek(endpoint) and model_id == DEEPSEEK_DEFAULT_MODEL)
        return ModelCapabilities(
            preset="deepseek",
            preset_source="auto" if auto_matched else "preset",
            requested_preset="auto" if auto_matched else "deepseek",
            tool_calling=True,
            vision=default_vision,
            image_role="tool",
            reasoning_format="deepseek",
            effort_levels=EFFORT_LEVELS,
            response_mode="sse",
            stream_usage=True,
            output_field="max_tokens",
            context_window=None,
            max_output_tokens=None,
            max_retries=2,
            overridden_fields=frozenset(),
            tested_status="untested",
        )
    if preset == "openai":
        return ModelCapabilities(
            preset="openai",
            preset_source="preset",
            requested_preset="openai",
            tool_calling=True,
            vision=False,
            image_role="user",
            reasoning_format="omit",
            effort_levels=(),
            response_mode="sse",
            stream_usage=True,
            output_field="max_completion_tokens",
            context_window=None,
            max_output_tokens=None,
            max_retries=2,
            overridden_fields=frozenset(),
            tested_status="untested",
        )
    if preset == "text_only":
        return ModelCapabilities(
            preset="text_only",
            preset_source="preset",
            requested_preset="text_only",
            tool_calling=False,
            vision=False,
            image_role="user",
            reasoning_format="omit",
            effort_levels=(),
            response_mode="sse",
            stream_usage=False,
            output_field="max_tokens",
            context_window=None,
            max_output_tokens=None,
            max_retries=2,
            overridden_fields=frozenset(),
            tested_status="untested",
        )
    # generic
    return ModelCapabilities(
        preset="generic",
        preset_source="auto" if auto_matched else "preset",
        requested_preset="auto" if auto_matched else "generic",
        tool_calling=True,
        vision=False,
        image_role="tool",
        reasoning_format="omit",
        effort_levels=(),
        response_mode="sse",
        stream_usage=True,
        output_field="max_tokens",
        context_window=None,
        max_output_tokens=None,
        max_retries=2,
        overridden_fields=frozenset(),
        tested_status="untested",
    )


def auto_preset_for(endpoint: str) -> str:
    """Return the automatic preset id for an endpoint."""
    return "deepseek" if is_official_deepseek(endpoint) else "generic"


_KIMI_CHAT = {
    "https://api.moonshot.cn/v1", "https://api.moonshot.ai/v1",
    "https://api.kimi.com/coding/v1", "https://api.kimi.ai/coding/v1",
}
_GLM_CHAT = {
    f"https://{host}/api/{route}paas/v4"
    for host in ("open.bigmodel.cn", "api.z.ai") for route in ("", "coding/")
}
_MINIMAX_MESSAGES = {
    f"https://{host}/anthropic"
    for host in ("api.minimax.cn", "api.minimaxi.com", "api.minimax.io", "api-us.minimax.io")
}


def _auto_defaults(endpoint: str, model: str, api: str, info: Optional[ModelInfo]) -> ModelCapabilities:
    """Start with protocol defaults, then apply known model limits and vendor features."""
    chat = api == "openai-completions"
    preset = auto_preset_for(endpoint) if chat else "generic"
    base = _preset_defaults(preset, endpoint, model, auto_matched=True)
    if info is not None:
        context, output = info.context_window, info.max_output_tokens
        base = replace(
            base,
            vision=info.vision,
            image_role="tool" if preset == "deepseek" else "user",
            context_window=min(MAX_CONTEXT, max(MIN_CONTEXT, context)) if context else None,
            max_output_tokens=min(MAX_OUTPUT_TOKENS, max(MIN_OUTPUT_TOKENS, output)) if output else None,
        )
    # models.dev's reasoning flag alone doesn't define accepted effort levels.
    try:
        canon = normalize_endpoint(endpoint)
    except Rejected:
        return base
    if chat and (canon in _KIMI_CHAT or canon in _GLM_CHAT):
        base = replace(base, replay_tool_reasoning=True)
        if canon in _KIMI_CHAT and model in ("kimi-k3.2-flash", "kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed"):
            levels = EFFORT_LEVELS[1:] if model == "kimi-k3.2-flash" else ("low", "high", "max")
            base = replace(base, reasoning_format="effort", effort_levels=levels)
    native_mini = (api == "anthropic-messages" and canon.removesuffix("/v1") in _MINIMAX_MESSAGES
                   and model in ("MiniMax-M4", "MiniMax-M4-Highspeed", "MiniMax-M3.1-Flash"))
    if native_mini or (chat and is_minimax_m4(endpoint, model)):
        base = replace(base, vision=True, image_role="user", reasoning_format="effort",
                       effort_levels=EFFORT_LEVELS[1:])
    return base


def validate_capabilities(caps: ModelCapabilities, *, user_context: Optional[int] = None) -> ModelCapabilities:
    """Strictly validate all capability fields and cross-field constraints."""
    if caps.preset not in CONCRETE_PRESETS:
        raise CapabilityError("invalid_capabilities", field="preset", message=f"未知预设：{caps.preset}")
    if caps.requested_preset not in PRESETS:
        raise CapabilityError("invalid_capabilities", field="preset", message=f"未知预设：{caps.requested_preset}")
    if not _is_bool(caps.tool_calling):
        raise CapabilityError("invalid_capabilities", field="tool_calling", message="tool_calling 必须是布尔值。")
    if not _is_bool(caps.vision):
        raise CapabilityError("invalid_capabilities", field="vision", message="vision 必须是布尔值。")
    if caps.vision and not caps.tool_calling:
        raise CapabilityError(
            "invalid_capabilities", field="vision",
            message="关闭工具调用（tool_calling）时不能启用视觉（vision）。",
        )
    if caps.image_role not in IMAGE_ROLES:
        raise CapabilityError(
            "invalid_capabilities", field="image_role",
            message="image_role 必须是 tool 或 user。",
        )
    if caps.reasoning_format not in REASONING_FORMATS:
        raise CapabilityError(
            "invalid_capabilities", field="reasoning_format",
            message="reasoning_format 必须是 omit、effort 或 deepseek。",
        )
    if not isinstance(caps.effort_levels, (tuple, list)):
        raise CapabilityError("invalid_capabilities", field="effort_levels", message="effort_levels 必须是列表。")
    levels = tuple(caps.effort_levels)
    for item in levels:
        if not isinstance(item, str) or item not in _EFFORT_SET:
            raise CapabilityError(
                "invalid_capabilities", field="effort_levels",
                message=f"effort_levels 包含未知档位：{item}",
            )
    if caps.reasoning_format == "omit":
        if levels:
            raise CapabilityError(
                "invalid_capabilities", field="effort_levels",
                message="reasoning_format 为 omit 时，effort_levels 必须为空。",
            )
    else:
        if not levels:
            raise CapabilityError(
                "invalid_capabilities", field="effort_levels",
                message="启用思考参数格式时，必须至少选择一个支持的档位。",
            )
    if caps.response_mode not in RESPONSE_MODES:
        raise CapabilityError(
            "invalid_capabilities", field="response_mode",
            message="response_mode 必须是 sse 或 json。",
        )
    if not _is_bool(caps.stream_usage):
        raise CapabilityError("invalid_capabilities", field="stream_usage", message="stream_usage 必须是布尔值。")
    if caps.response_mode == "json" and caps.stream_usage:
        raise CapabilityError(
            "invalid_capabilities", field="stream_usage",
            message="普通 JSON 响应模式（json）不能启用流式用量（stream_usage）。",
        )
    if caps.output_field not in OUTPUT_FIELDS:
        raise CapabilityError(
            "invalid_capabilities", field="output_field",
            message="output_field 必须是 max_tokens 或 max_completion_tokens。",
        )
    if caps.context_window is not None:
        if not _is_int(caps.context_window) or not (MIN_CONTEXT <= caps.context_window <= MAX_CONTEXT):
            raise CapabilityError(
                "invalid_capabilities", field="context_window",
                message=f"context_window 必须在 {MIN_CONTEXT:,} 到 {MAX_CONTEXT:,} 之间。",
            )
    if caps.max_output_tokens is not None:
        if not _is_int(caps.max_output_tokens) or not (MIN_OUTPUT_TOKENS <= caps.max_output_tokens <= MAX_OUTPUT_TOKENS):
            raise CapabilityError(
                "invalid_capabilities", field="max_output_tokens",
                message=f"max_output_tokens 必须在 {MIN_OUTPUT_TOKENS} 到 {MAX_OUTPUT_TOKENS:,} 之间。",
            )
    eff_ctx = None
    if user_context is not None:
        eff_ctx = caps.effective_context(user_context)
    elif caps.context_window is not None:
        eff_ctx = caps.context_window
    if eff_ctx is not None and caps.max_output_tokens is not None and caps.max_output_tokens >= eff_ctx:
        raise CapabilityError(
            "invalid_capabilities", field="max_output_tokens",
            message="max_output_tokens 必须小于有效上下文窗口（context_window）。",
        )
    if not _is_int(caps.max_retries) or caps.max_retries not in RETRY_COUNTS:
        raise CapabilityError(
            "invalid_capabilities", field="max_retries",
            message="max_retries 只能为 0、1 或 2。",
        )
    # Normalize effort_levels order deterministically
    ordered_levels = tuple(level for level in EFFORT_LEVELS if level in levels)
    if ordered_levels != caps.effort_levels:
        caps = replace(caps, effort_levels=ordered_levels)
    return caps


def _parse_override_fields(raw_fields: Any) -> Dict[str, Any]:
    if raw_fields is None:
        return {}
    if not isinstance(raw_fields, Mapping):
        raise CapabilityError("invalid_capabilities", field="fields", message="覆盖字段必须是对象。")
    unknown = set(raw_fields.keys()) - _OVERRIDE_FIELD_SET
    if unknown:
        name = sorted(unknown)[0]
        raise CapabilityError("invalid_capabilities", field=str(name), message=f"未知能力字段：{name}")
    out: Dict[str, Any] = {}
    for key, value in raw_fields.items():
        if key in ("tool_calling", "vision", "stream_usage"):
            if not _is_bool(value):
                raise CapabilityError("invalid_capabilities", field=key, message=f"{key} 必须是布尔值。")
            out[key] = value
        elif key in ("image_role", "reasoning_format", "response_mode", "output_field"):
            if not isinstance(value, str):
                raise CapabilityError("invalid_capabilities", field=key, message=f"{key} 必须是字符串。")
            out[key] = value
        elif key == "effort_levels":
            if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
                raise CapabilityError("invalid_capabilities", field=key, message="effort_levels 必须是字符串列表。")
            out[key] = tuple(value)
        elif key in ("context_window", "max_output_tokens"):
            if value is not None and not _is_int(value):
                raise CapabilityError("invalid_capabilities", field=key, message=f"{key} 必须是整数或空值。")
            out[key] = value
        elif key == "max_retries":
            if not _is_int(value) or value not in RETRY_COUNTS:
                raise CapabilityError("invalid_capabilities", field=key, message="max_retries 只能为 0、1 或 2。")
            out[key] = value
    return out


def resolve_capabilities(
    provider_id: str,
    endpoint: str,
    model: str,
    override: Optional[Mapping[str, Any]] = None,
    *,
    user_context: Optional[int] = None,
    api: str = "openai-completions",
    model_info: Optional[ModelInfo] = None,
) -> ModelCapabilities:
    """Resolve effective capabilities: auto preset -> explicit preset -> field overrides."""
    requested_preset = "auto"
    raw_fields: Dict[str, Any] = {}
    if override is not None:
        if not isinstance(override, Mapping):
            raise CapabilityError("invalid_capabilities", field="override", message="能力配置格式无效。")
        if "preset" in override and override["preset"] is not None:
            preset_val = override["preset"]
            if not isinstance(preset_val, str) or preset_val not in PRESETS:
                raise CapabilityError("invalid_capabilities", field="preset", message=f"未知预设：{preset_val}")
            requested_preset = preset_val
        raw_fields = _parse_override_fields(override.get("fields"))

    if requested_preset == "auto":
        base = _auto_defaults(endpoint, model, api, model_info)
        if model_info is not None:
            if raw_fields.get("tool_calling") is False:
                base = replace(base, vision=False)
            window = raw_fields.get("context_window", base.context_window) or MAX_CONTEXT
            if base.max_output_tokens is not None:
                base = replace(base, max_output_tokens=min(base.max_output_tokens, window - 1,
                                                           (user_context or MAX_CONTEXT) - 1))
    else:
        base = _preset_defaults(requested_preset, endpoint, model, auto_matched=False)

    if raw_fields:
        merged_kwargs: Dict[str, Any] = dict(raw_fields)
        # Preserve cross-field clarity: if user switches reasoning_format to omit without specifying effort_levels,
        # keep it empty only if caller explicitly omitted effort_levels AND format changed via preset or override.
        if "reasoning_format" in raw_fields and raw_fields["reasoning_format"] == "omit" and "effort_levels" not in raw_fields:
            merged_kwargs["effort_levels"] = ()
        if "response_mode" in raw_fields and raw_fields["response_mode"] == "json" and "stream_usage" not in raw_fields:
            merged_kwargs["stream_usage"] = False
        overridden = frozenset(raw_fields.keys())
        caps = replace(
            base,
            preset_source="override",
            requested_preset=requested_preset,
            overridden_fields=overridden,
            **merged_kwargs,
        )
    else:
        caps = base
    return validate_capabilities(caps, user_context=user_context)


def build_override(
    preset: str,
    fields: Optional[Mapping[str, Any]],
    endpoint: str,
    model: str,
    *,
    user_context: Optional[int] = None,
    api: str = "openai-completions",
    model_info: Optional[ModelInfo] = None,
) -> Dict[str, Any]:
    """Validate and compact an override dict containing only differences from the preset."""
    if not isinstance(preset, str) or preset not in PRESETS:
        raise CapabilityError("invalid_capabilities", field="preset", message=f"未知预设：{preset}")
    parsed = _parse_override_fields(fields)
    base = resolve_capabilities("", endpoint, model, {"preset": preset}, user_context=user_context,
                                api=api, model_info=model_info)

    diff: Dict[str, Any] = {}
    for key, value in parsed.items():
        if key == "effort_levels":
            ordered = tuple(level for level in EFFORT_LEVELS if level in value)
            if ordered != base.effort_levels:
                diff[key] = list(ordered)
        else:
            if value != getattr(base, key):
                diff[key] = value
    candidate = {"preset": preset, "fields": diff}
    # Validate the resolved result (including raw parsed fields to catch explicit conflicts like json + stream_usage=True)
    raw_candidate = {"preset": preset, "fields": parsed}
    resolve_capabilities("", endpoint, model, raw_candidate, user_context=user_context,
                         api=api, model_info=model_info)
    return candidate


def _read_raw_setting(settings: Any, key: str) -> Any:
    if settings is None:
        return None
    full_key = f"agent/{key}"
    try:
        getter = getattr(settings, "get", None)
        if callable(getter) and not hasattr(settings, "value"):
            return getter(full_key, None)
        getter = getattr(settings, "value", None)
        if callable(getter):
            return getter(full_key, None)
    except Exception:
        return None
    return None


def _write_raw_setting(settings: Any, key: str, value: Any) -> None:
    if settings is None:
        return
    full_key = f"agent/{key}"
    try:
        setter = getattr(settings, "set", None)
        if callable(setter) and not hasattr(settings, "setValue"):
            setter(full_key, value)
            return
        setter = getattr(settings, "setValue", None)
        if callable(setter):
            setter(full_key, value)
    except Exception:
        pass


class CapabilityStore:
    """Stores non-sensitive model capability overrides under ``agent/model_capabilities_v1``.

    Entries are indexed by a SHA-256 digest of ``(provider_id, canonical_endpoint, model)``
    and tagged only with ``provider_ref = sha256("provider:" + provider_id)[:24]`` so
    deleting a provider cleans up its overrides without ever writing URLs, keys, headers,
    images, or conversation content to settings.
    """

    def __init__(self, settings: Any = None) -> None:
        self._settings = settings
        self._memory: Dict[str, Dict[str, Any]] = {}
        self.revision: int = 0
        self._load_error: Optional[CapabilityError] = None
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._loaded = False

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        raw = _read_raw_setting(self._settings, SETTINGS_KEY)
        if raw is None or raw == "":
            self._entries = {}
            self._load_error = None
            return
        try:
            if isinstance(raw, str):
                data = json.loads(raw)
            elif isinstance(raw, Mapping):
                data = dict(raw)
            else:
                raise CapabilityError(
                    "invalid_capabilities", field=SETTINGS_KEY,
                    message="模型能力配置格式损坏，请恢复默认值或重新保存。",
                )
            if not isinstance(data, Mapping):
                raise CapabilityError(
                    "invalid_capabilities", field=SETTINGS_KEY,
                    message="模型能力配置根对象无效。",
                )
            version = data.get("version")
            if not _is_int(version) or version != SCHEMA_VERSION:
                raise CapabilityError(
                    "invalid_capabilities", field="version",
                    message=f"不支持的模型能力配置版本：{version}",
                )
            entries = data.get("entries")
            if not isinstance(entries, Mapping):
                raise CapabilityError(
                    "invalid_capabilities", field="entries",
                    message="模型能力配置缺少有效的 entries 字段。",
                )
            cleaned: Dict[str, Dict[str, Any]] = {}
            for key, item in entries.items():
                if not isinstance(key, str) or not isinstance(item, Mapping):
                    raise CapabilityError(
                        "invalid_capabilities", field="entries",
                        message="模型能力配置条目损坏。",
                    )
                cleaned[key] = dict(item)
            self._entries = cleaned
            self._load_error = None
        except CapabilityError as exc:
            self._entries = {}
            self._load_error = exc
        except (ValueError, TypeError, RecursionError):
            self._entries = {}
            self._load_error = CapabilityError(
                "invalid_capabilities", field=SETTINGS_KEY,
                message="模型能力配置 JSON 无法解析。",
            )

    def _persist(self) -> None:
        if self._settings is None:
            return
        payload = {"version": SCHEMA_VERSION, "entries": self._entries}
        _write_raw_setting(self._settings, SETTINGS_KEY, json.dumps(payload, ensure_ascii=False, sort_keys=True))

    def load_error(self) -> Optional[CapabilityError]:
        self._ensure_loaded()
        return self._load_error

    def _raw_entry(self, provider_id: str, endpoint: str, model: str, api: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        self._ensure_loaded()
        key = scope_key(provider_id, endpoint, model, api)
        if key in self._memory:
            return key, self._memory[key]
        if self._load_error is not None:
            raise self._load_error
        return key, self._entries.get(key)

    def get_override(self, provider_id: str, endpoint: str, model: str, *,
                     api: str = "openai-completions") -> Optional[Dict[str, Any]]:
        _key, entry = self._raw_entry(provider_id, endpoint, model, api)
        if entry is None:
            return None
        return {
            "preset": entry.get("preset", "auto"),
            "fields": dict(entry.get("fields") or {}),
        }

    def resolve(
        self,
        provider_id: str,
        endpoint: str,
        model: str,
        *,
        user_context: Optional[int] = None,
        api: str = "openai-completions",
        model_info: Optional[ModelInfo] = None,
    ) -> ModelCapabilities:
        _, entry = self._raw_entry(provider_id, endpoint, model, api)
        return resolve_capabilities(provider_id, endpoint, model, entry, user_context=user_context,
                                    api=api, model_info=model_info)

    def save_override(
        self,
        provider_id: str,
        endpoint: str,
        model: str,
        preset: str,
        fields: Optional[Mapping[str, Any]] = None,
        *,
        persist: bool = True,
        user_context: Optional[int] = None,
        api: str = "openai-completions",
        model_info: Optional[ModelInfo] = None,
    ) -> ModelCapabilities:
        self._ensure_loaded()
        if persist and self._load_error is not None:
            raise self._load_error
        candidate = build_override(preset, fields, endpoint, model, user_context=user_context,
                                   api=api, model_info=model_info)
        caps = resolve_capabilities(provider_id, endpoint, model, candidate, user_context=user_context,
                                    api=api, model_info=model_info)
        key = scope_key(provider_id, endpoint, model, api)
        record = {
            "provider_ref": provider_digest(provider_id),
            "preset": candidate["preset"],
            "fields": candidate["fields"],
        }
        if not persist:
            if candidate["preset"] == "auto" and not candidate["fields"]:
                self._memory.pop(key, None)
            else:
                self._memory[key] = record
            self.revision += 1
            return caps
        self._memory.pop(key, None)
        if candidate["preset"] == "auto" and not candidate["fields"]:
            self._entries.pop(key, None)
        else:
            self._entries[key] = record
        self._persist()
        self.revision += 1
        return caps

    def reset_override(self, provider_id: str, endpoint: str, model: str, *, api: str = "openai-completions") -> bool:
        self._ensure_loaded()
        key = scope_key(provider_id, endpoint, model, api)
        removed = False
        if key in self._memory:
            self._memory.pop(key, None)
            removed = True
        if key in self._entries:
            self._entries.pop(key, None)
            self._persist()
            removed = True
        if removed:
            self.revision += 1
        return removed

    def reset_corrupted_store(self) -> None:
        """Explicit user action to discard an unreadable/unsupported capability store."""
        self._loaded = True
        self._load_error = None
        self._entries = {}
        self._persist()
        self.revision += 1

    def delete_provider(self, provider_id: str) -> int:
        self._ensure_loaded()
        pref = provider_digest(provider_id)
        removed = 0
        for key in [k for k, v in self._memory.items() if v.get("provider_ref") == pref]:
            self._memory.pop(key, None)
            removed += 1
        persisted_keys = [k for k, v in self._entries.items() if v.get("provider_ref") == pref]
        if persisted_keys:
            for key in persisted_keys:
                self._entries.pop(key, None)
                removed += 1
            self._persist()
        if removed:
            self.revision += 1
        return removed

    def clear_memory(self) -> None:
        if self._memory:
            self._memory.clear()
            self.revision += 1


__all__ = [
    "SETTINGS_KEY",
    "SUPPORTED_APIS",
    "SCHEMA_VERSION",
    "DEEPSEEK_HOST",
    "DEEPSEEK_DEFAULT_MODEL",
    "LOCAL_HOSTS",
    "DEFAULT_CONTEXT",
    "MIN_CONTEXT",
    "MAX_CONTEXT",
    "MIN_OUTPUT_TOKENS",
    "MAX_OUTPUT_TOKENS",
    "EFFORT_LEVELS",
    "PRESETS",
    "CONCRETE_PRESETS",
    "PRESET_LABELS",
    "IMAGE_ROLES",
    "REASONING_FORMATS",
    "RESPONSE_MODES",
    "OUTPUT_FIELDS",
    "RETRY_COUNTS",
    "OVERRIDE_FIELDS",
    "CapabilityError",
    "ModelCapabilities",
    "CapabilityStore",
    "validate_endpoint",
    "normalize_endpoint",
    "is_official_deepseek",
    "is_local_endpoint",
    "recipient_id",
    "recipient_digest",
    "provider_digest",
    "scope_key",
    "auto_preset_for",
    "validate_capabilities",
    "resolve_capabilities",
    "build_override",
]
