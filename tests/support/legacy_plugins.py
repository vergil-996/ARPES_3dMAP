# -*- coding: utf-8 -*-
"""旧 1.x 官方插件源码夹具的定位与打包入口。

Wave 4 起仓库里的 ``plugins/`` 已重写为 2.0 协议；仍在验证**旧 1.x 宿主**
（``bandscope/extensions/*``）的测试改用 ``tests/extensions/_legacy_plugins/`` 里
逐字节保留的 1.x 源码（从提交 ``57aa98e`` 抽出）。Wave 5 清退旧 API 时，夹具与
``tests/extensions/**``、``bandscope/extensions/**`` 一并删除。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

#: 1.x 插件源码夹具根目录。
LEGACY_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "extensions" / "_legacy_plugins"


def legacy_plugin_dir(plugin_id: str) -> Path:
    """返回某个官方插件的 1.x 源码目录；缺失时显式报错。"""
    path = LEGACY_PLUGIN_ROOT / str(plugin_id)
    if not path.is_dir():
        raise FileNotFoundError(f"缺少 1.x 插件源码夹具：{path}")
    return path


def build_legacy_package(plugin_id: str, output_dir: Any, app_version: str = "") -> Path:
    """从 1.x 夹具目录打 1.x 包。

    等价于 ``scripts.release.build_plugin.build``，只是把插件源目录临时指向夹具根，
    因此仍走同一条 1.x 打包链（确定性条目、重开验包）。
    """
    from unittest import mock

    from scripts.release import build_plugin

    with mock.patch.object(build_plugin, "PLUGIN_SOURCE_ROOT", LEGACY_PLUGIN_ROOT):
        return build_plugin.build(plugin_id, output_dir, app_version)
