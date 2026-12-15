# -*- coding: utf-8 -*-
"""产品随附插件目录。

每个子目录是一个随附插件（`plugin.json` + `entry.py` + 模块内实现），由
`bandscope/builtin/product_manifest.json` 统一声明。本包导入无副作用：不在这里
导入任何插件模块，也不创建控件、线程或全局单例。
"""
from __future__ import annotations

__all__: list = []
