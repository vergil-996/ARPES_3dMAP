# -*- coding: utf-8 -*-
"""BandScope 2.0 常驻微内核。

本包零业务逻辑：只依赖标准库、基础第三方库（packaging / cryptography /
启动阶段按序导入的 PyQt5）与 ``bandscope.contracts``。严禁导入
``bandscope.builtin.*`` 或 ``plugins.*``，也不得在发现阶段导入插件源码。

``__init__`` 保持轻量：不导入 Qt、不读磁盘、不注册任何全局单例。
"""
from __future__ import annotations

#: 内核模块布局版本（区别于契约版本）。
KERNEL_SCHEMA_VERSION = 1

__all__ = ["KERNEL_SCHEMA_VERSION"]
