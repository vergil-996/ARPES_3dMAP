# -*- coding: utf-8 -*-
"""旧启动入口的薄转发：BandScope 2.0 起由微内核引导。

核销矩阵 §2.2 要求本模块保留为薄转发入口，避免外部脚本断链：``main()`` 转发到
:func:`bandscope.kernel.bootstrap.main`，``resource_path()`` 转发到
:func:`bandscope.core.resources.resource_path`。模块导入期不再配置 Qt、不再创建
``QApplication``，也不再导入旧单体。
"""
from __future__ import annotations

from bandscope.core.resources import resource_path
from bandscope.kernel.bootstrap import main

__all__ = ["APP_FEEDBACK_STYLE", "main", "resource_path"]


def __getattr__(name):
    """``APP_FEEDBACK_STYLE`` 惰性取自外壳，避免导入期拉起 Qt。"""
    if name == "APP_FEEDBACK_STYLE":
        from bandscope.builtin.shell.feedback_style import app_feedback_style

        return app_feedback_style()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
