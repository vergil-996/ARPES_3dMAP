# -*- coding: utf-8 -*-
"""BandScope 2.0 公共契约层。

所有服务、扩展点与数据结构的唯一接口权威。导入本包无任何副作用：不含 Qt/VTK
导入，不注册菜单、工具、线程或全局单例。

子模块按「纯数据 / 界面」严格分开：

- 纯数据（零 Qt/VTK）：``errors``、``plugin``、``services``、``data``、
  ``compute``、``canvas``、``persistence``、``agent``
- 界面契约（唯一允许导入 PyQt5）：``ui``

本文件刻意不导入任何子模块，``import bandscope.contracts`` 不会连带拉起 Qt。
"""
from __future__ import annotations

#: 契约冻结版本。Wave 0 冻结为 rc1；契约变更必须经 R0-Integrator 发版。
CONTRACTS_VERSION = "2.0-rc1"

#: 刻意不含 ``ui``：``from bandscope.contracts import *`` 不得连带拉起 PyQt5。
__all__ = [
    "CONTRACTS_VERSION",
    "errors",
    "plugin",
    "services",
    "data",
    "compute",
    "canvas",
    "persistence",
    "agent",
    "params",
]
