# -*- coding: utf-8 -*-
"""按插件实例令牌隔离的运行时注册表（界面工厂经贡献方 ctx 取回自己的运行时）。"""
from __future__ import annotations

from typing import Any, Dict, Optional

_RUNTIMES: Dict[str, Any] = {}


def register_runtime(instance_token: str, runtime: Any) -> None:
    token = str(instance_token or "")
    if token:
        _RUNTIMES[token] = runtime


def unregister_runtime(instance_token: str) -> None:
    _RUNTIMES.pop(str(instance_token or ""), None)


def runtime_for_context(ctx: Any) -> Optional[Any]:
    token = str(getattr(ctx, "instance_token", "") or "")
    runtime = _RUNTIMES.get(token)
    if runtime is not None:
        return runtime
    plugin_id = str(getattr(ctx, "plugin_id", "") or "")
    for candidate in _RUNTIMES.values():
        if str(getattr(candidate, "plugin_id", "") or "") == plugin_id:
            return candidate
    return None


__all__ = ["register_runtime", "unregister_runtime", "runtime_for_context"]
