# -*- coding: utf-8 -*-
"""随包资源路径解析：源码树与 PyInstaller 冻结包共用。

1.x 由 ``bandscope.app.startup`` 提供 ``resource_path``；2.0 把它放进共享纯库，
导出与外壳等模块因此不必为解析 ``assets/`` 拉起 Qt。模块导入零副作用。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

__all__ = ["resource_path"]


def resource_path(relative_path: str) -> str:
    """把随包相对路径解析成绝对路径；冻结包以 ``sys._MEIPASS`` 为根。"""
    base_path = getattr(sys, "_MEIPASS", str(Path(__file__).resolve().parents[2]))
    return os.path.join(base_path, relative_path)
