# -*- coding: utf-8 -*-
"""随附插件 `builtin.workspace`：多数据源工作区与两级空白视图服务。

导入本包保持轻量，不创建界面；入口符号位于 :mod:`bandscope.builtin.workspace.entry`。
"""
from __future__ import annotations

__all__ = ["WorkspacePlugin"]


def __getattr__(name: str):
    if name == "WorkspacePlugin":
        from .entry import WorkspacePlugin

        return WorkspacePlugin
    raise AttributeError(name)
