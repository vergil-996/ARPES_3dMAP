# -*- coding: utf-8 -*-
"""插件实例运行时的进程内查表（供模块级槽位工厂拿回自己的运行时）。

只保存当前活动实例的运行时引用，键为 PluginContext.instance_token；
不保存任何服务实现，也不在导入期产生副作用。
"""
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
