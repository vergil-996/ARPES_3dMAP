# -*- coding: utf-8 -*-
"""跨插件服务调用的调用方身份上下文。

内核的服务代理在每次跨插件方法调用与属性访问期间把调用方插件的 ``plugin_id``
写入本模块的 ``ContextVar``，供画布等插件在不扩展冻结契约签名的前提下把叠加层、
工具与页面归属到真实提供者。上下文只在代理调用期间有效，调用结束即恢复，绝不
读取调用方在参数里自报的身份。
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator, Optional

_CURRENT_CALLER_PLUGIN_ID: ContextVar[Optional[str]] = ContextVar(
    "bandscope_caller_plugin_id", default=None
)
_CURRENT_CALLER_CONTEXT: ContextVar[Optional[Any]] = ContextVar(
    "bandscope_caller_context", default=None
)


def current_caller_plugin_id() -> Optional[str]:
    """返回当前跨插件调用的调用方 ``plugin_id``；不在代理调用中时返回 ``None``。"""
    value = _CURRENT_CALLER_PLUGIN_ID.get()
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def current_caller_context() -> Optional[Any]:
    """返回当前跨插件调用方的 ``PluginContext``（如已知，仅限平台内部使用）。"""
    return _CURRENT_CALLER_CONTEXT.get()


@contextmanager
def caller_scope(plugin_id: Optional[str], *, context: Optional[Any] = None) -> Iterator[None]:
    """在 ``with`` 块内把当前调用方 ``plugin_id`` 与可选上下文设为给定值。"""
    value = str(plugin_id).strip() if plugin_id is not None else ""
    token = _CURRENT_CALLER_PLUGIN_ID.set(value or None)
    context_token = _CURRENT_CALLER_CONTEXT.set(context)
    try:
        yield
    finally:
        _CURRENT_CALLER_CONTEXT.reset(context_token)
        _CURRENT_CALLER_PLUGIN_ID.reset(token)


__all__ = ["caller_scope", "current_caller_context", "current_caller_plugin_id"]
