# -*- coding: utf-8 -*-
"""随附插件 `builtin.canvas`：2D/3D 渲染面、原图输入路由与叠加层引擎。

本包只通过 `bandscope/contracts/` 的公开接口与内核及其他插件协作；实现模块
不在包导入时加载，由内核在激活 `entry:CanvasPlugin` 时按需导入。
"""
from __future__ import annotations

__all__: list = []
