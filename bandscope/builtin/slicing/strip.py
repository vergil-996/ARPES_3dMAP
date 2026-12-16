# -*- coding: utf-8 -*-
"""路径切片底条（anchor:bottom.path_strip）的模块级工厂。"""
from __future__ import annotations

from PyQt5.QtWidgets import QWidget

from bandscope.builtin.slicing.path_slice_controls import PathSegmentBar

from .registry import runtime_for_context


def create_path_strip(parent, ctx):
    """模块级槽位工厂：只用传入的 PluginContext 找运行时并绑定路径底条。"""
    runtime = runtime_for_context(ctx)
    parent_widget = parent if isinstance(parent, QWidget) else None
    bar = PathSegmentBar(parent_widget)
    if runtime is not None:
        runtime.attach_strip(bar)
    return bar
