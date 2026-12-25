# -*- coding: utf-8 -*-
"""builtin.canvas 的 3D 渲染质量与 3D 坐标轴设置存储读写。

设置窗口不再提供「3D 渲染质量」页：3D 取样质量由画布悬浮工具栏的页级三态显示
平滑决定；页面未显式设置平滑时，仍沿用本机已存档的 ``render_3d_quality``
（缺省为旧版兼容）。本模块只保留画布服务启动读取存档所需的键与规范化函数，
以及「显示 3D 坐标轴」开关（``show_3d_axes`` 键，默认开启）的存储读写。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from bandscope.core.display_style import resolved_render_quality

RENDER_QUALITY_SETTING_KEY = "render_3d_quality"
SHOW_3D_AXES_SETTING_KEY = "show_3d_axes"
DEFAULT_SHOW_3D_AXES = True


def normalise_stored_quality(raw: Any) -> Optional[dict]:
    """把设置存储里的原始值收敛为规范质量字典；缺省/无效返回 None。"""
    if not isinstance(raw, Mapping):
        return None
    if raw.get("mode") not in ("legacy", "explicit"):
        return None
    return resolved_render_quality(dict(raw))


def initial_quality_from_store(store: Any) -> Optional[dict]:
    """读取设置存储中的 3D 渲染质量；缺失或畸形保持缺省（None）。"""
    if store is None:
        return None
    try:
        raw = store.get(RENDER_QUALITY_SETTING_KEY)
    except Exception:
        return None
    return normalise_stored_quality(raw)


def normalise_show_3d_axes(raw: Any) -> bool:
    """把设置存储里的原始值收敛为布尔值；缺省或无效回退默认开启。"""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no"):
            return False
    return bool(DEFAULT_SHOW_3D_AXES)


def initial_show_axes_from_store(store: Any) -> bool:
    """读取设置存储中的 3D 坐标轴开关；缺失或畸形回退默认开启（与 1.x 一致）。"""
    if store is None:
        return bool(DEFAULT_SHOW_3D_AXES)
    try:
        raw = store.get(SHOW_3D_AXES_SETTING_KEY)
    except Exception:
        return bool(DEFAULT_SHOW_3D_AXES)
    return normalise_show_3d_axes(raw)


__all__ = [
    "DEFAULT_SHOW_3D_AXES",
    "RENDER_QUALITY_SETTING_KEY",
    "SHOW_3D_AXES_SETTING_KEY",
    "initial_quality_from_store",
    "initial_show_axes_from_store",
    "normalise_show_3d_axes",
    "normalise_stored_quality",
]
