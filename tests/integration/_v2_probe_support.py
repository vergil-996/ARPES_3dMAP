# -*- coding: utf-8 -*-
"""Merge Gate 2 的两个纯外部探针插件源码。

两个探针都只使用冻结契约（`bandscope/contracts/**`），不含任何宿主私有访问：

- `probe.denoise_empty_view`：在「去噪」卡片**下方**贡献一个按钮，点击后调用
  `core.workspace.open_empty_view()`（Level 1 空白视图槽）。
- `probe.denoise_duplicate`：同一位置贡献按钮，点击后调用 `core.workspace.duplicate_page()`。

按钮用 `objectName` 标记，便于测试在真实窗口里定位并点击；工厂是模块级函数，
按 Wave 1 的裁定不得携带宿主服务的绑定方法。
"""
from __future__ import annotations

import json
from pathlib import Path

PROBE_EMPTY_VIEW_ID = "probe.denoise_empty_view"
PROBE_DUPLICATE_ID = "probe.denoise_duplicate"

EMPTY_VIEW_BUTTON_NAME = "probe_denoise_empty_view_button"
DUPLICATE_BUTTON_NAME = "probe_denoise_duplicate_button"

DENOISE_ANCHOR = "anchor:card.denoise"
CARD_SLOT = "sidebar.right.cards"

_COMMON_HEADER = '''"""去噪卡片下方的外部探针插件（Merge Gate 2）。"""
from __future__ import annotations

from PyQt5 import QtWidgets

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_WORKSPACE, EXT_UI_SLOTS
from bandscope.contracts.ui import AnchorSpec, SlotContribution

PLUGIN_ID = __PLUGIN_ID__
BUTTON_NAME = __BUTTON_NAME__
'''

_EMPTY_VIEW_BODY = '''

def _record(ctx, receipt):
    """把回执写进本插件自己的设置存储，便于测试读取。"""
    store = ctx.settings_store()
    history = list(store.get("receipts", []))
    history.append(receipt.to_dict())
    store.set("receipts", history)


def _make_button(parent, ctx):
    button = QtWidgets.QPushButton("新增空白视图", parent)
    button.setObjectName(BUTTON_NAME)

    def _on_clicked():
        workspace = ctx.get_service(CORE_WORKSPACE)
        _record(ctx, workspace.open_empty_view())

    button.clicked.connect(_on_clicked)
    return button


class ProbePlugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=f"{PLUGIN_ID}:denoise_button",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=10.0,
                widget_factory=_make_button,
            ),
        )
'''

_DUPLICATE_BODY = '''

def _record(ctx, receipt):
    """把回执写进本插件自己的设置存储，便于测试读取。"""
    store = ctx.settings_store()
    history = list(store.get("receipts", []))
    history.append(receipt.to_dict())
    store.set("receipts", history)


def _make_button(parent, ctx):
    button = QtWidgets.QPushButton("复制当前视图", parent)
    button.setObjectName(BUTTON_NAME)

    def _on_clicked():
        workspace = ctx.get_service(CORE_WORKSPACE)
        _record(ctx, workspace.duplicate_page())

    button.clicked.connect(_on_clicked)
    return button


class ProbePlugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=f"{PLUGIN_ID}:denoise_button",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=20.0,
                widget_factory=_make_button,
            ),
        )
'''


def _render(plugin_id: str, button_name: str, body: str) -> str:
    header = _COMMON_HEADER.replace("__PLUGIN_ID__", json.dumps(plugin_id)).replace(
        "__BUTTON_NAME__", json.dumps(button_name)
    )
    return header + body


EMPTY_VIEW_SOURCE = _render(PROBE_EMPTY_VIEW_ID, EMPTY_VIEW_BUTTON_NAME, _EMPTY_VIEW_BODY)
DUPLICATE_SOURCE = _render(PROBE_DUPLICATE_ID, DUPLICATE_BUTTON_NAME, _DUPLICATE_BODY)


def manifest_for(plugin_id: str, name: str) -> dict:
    return {
        "manifest_version": 2,
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "id": plugin_id,
        "name": name,
        "version": "1.0.0",
        "entry_point": "entry:ProbePlugin",
        "description": "Merge Gate 2 外部探针：在去噪卡片下方贡献按钮并调用工作区契约。",
        "author": "R0-Integrator",
        "consumes_services": [
            {"service_id": "core.workspace", "version": ">=2.0,<3.0", "optional": False}
        ],
        "contributes": {"ui_slots": [f"{plugin_id}:denoise_button"]},
        "permissions": ["workspace_write"],
    }


def write_probe_plugin(root: Path, plugin_id: str, source: str, name: str) -> Path:
    """把探针插件写进临时插件根，返回插件目录。"""
    directory = root / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(
        json.dumps(manifest_for(plugin_id, name), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (directory / "entry.py").write_text(source, encoding="utf-8")
    return directory
