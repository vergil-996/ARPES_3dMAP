# -*- coding: utf-8 -*-
"""进程内运行时查表（供模块级槽位/动作工厂取回自己的运行时）。"""
from __future__ import annotations

from typing import Any, Dict

_RUNTIMES: Dict[str, Any] = {}


def register_runtime(instance_token: str, runtime: Any) -> None:
    token = str(instance_token or "")
    if token:
        _RUNTIMES[token] = runtime


def unregister_runtime(instance_token: str) -> None:
    token = str(instance_token or "")
    if token:
        _RUNTIMES.pop(token, None)


def runtime_for_context(ctx: Any) -> Any:
    if ctx is None:
        return None
    token = getattr(ctx, "instance_token", "")
    try:
        return _RUNTIMES.get(str(token or ""))
    except Exception:
        return None


__all__ = ["register_runtime", "runtime_for_context", "unregister_runtime"]
