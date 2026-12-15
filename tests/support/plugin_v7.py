# -*- coding: utf-8 -*-
"""Synthetic API 7 plugin and isolated helpers for host axis-slice tests.

Only temporary directories and synthetic sources are used. The plugin exposes a
panel button that calls host.create_axis_slices() and keeps one API 6 read-only
numeric action so tests can verify API 6 capability stays available on API 7.
"""
from __future__ import annotations

from pathlib import Path

from bandscope.extensions.plugin_manager import install_package
from tests.support.plugins import make_plugin_archive, manifest_payload, synthetic_source

V7_PLUGIN_ID = "tri_axis_demo"
V7_PLUGIN_VERSION = "1.0.0"
V7_CAPABILITIES = ("opacity_multiplier", "host_axis_slices")

V7_ENTRY_SOURCE = '''# -*- coding: utf-8 -*-
import numpy as np
from PyQt5.QtWidgets import QPushButton, QVBoxLayout, QWidget

from bandscope.extensions.api import NumericMap2D, Plugin as BasePlugin, PluginAction


ACTION = PluginAction(
    action_id="echo_map",
    inputs=("map2d",),
    params=(),
    output="map2d",
    side_effect="read_only",
    title="回显二维图",
)


class Plugin(BasePlugin):
    def __init__(self):
        self.host = None
        self.panel = None
        self.button = None
        self.last_receipt = None

    def numeric_actions(self):
        return (ACTION,)

    def compute_numeric_action(self, action_id, inputs, params, cancel, progress):
        item = inputs[0]
        cancel.raise_if_cancelled()
        progress(0.5, "计算")
        result = NumericMap2D(
            x=np.asarray(item.axes[0].values, dtype=float),
            y=np.asarray(item.axes[1].values, dtype=float),
            data=np.array(item.data, dtype=float, copy=True),
            x_label=item.axes[0].label,
            x_unit=item.axes[0].unit,
            y_label=item.axes[1].label,
            y_unit=item.axes[1].unit,
            value_label=item.value_label,
            value_unit=item.value_unit,
            title="回显",
        )
        progress(1.0, "完成")
        return result

    def create_panel(self, host):
        self.host = host
        panel = QWidget()
        layout = QVBoxLayout(panel)
        button = QPushButton("生成 XY / XZ / YZ 切片")
        button.clicked.connect(self._on_click)
        layout.addWidget(button)
        self.panel = panel
        self.button = button
        return panel

    def _on_click(self):
        self.last_receipt = self.host.create_axis_slices()
        return self.last_receipt

    def create_slices(self, page_id=None, **kwargs):
        self.last_receipt = self.host.create_axis_slices(page_id, **kwargs)
        return self.last_receipt

    def release(self):
        self.panel = None
        self.button = None
        self.host = None
'''


def install_v7(
    root,
    plugin_id=V7_PLUGIN_ID,
    *,
    version=V7_PLUGIN_VERSION,
    capabilities=None,
    api_version=7,
):
    root = Path(root)
    caps = list(V7_CAPABILITIES if capabilities is None else capabilities)
    manifest = manifest_payload(
        plugin_id,
        name="三向切片演示",
        version=version,
        api_version=api_version,
        capabilities=caps,
    )
    archive = make_plugin_archive(
        root / "staging" / f"{plugin_id}.bsplugin",
        manifest=manifest,
        entry_source=V7_ENTRY_SOURCE,
    )
    return install_package(archive, root=root, source=synthetic_source())

V7_FLOW_PLUGIN_ID = "tri_axis_flow"
V7_FLOW_PLUGIN_VERSION = "1.0.0"
V7_FLOW_CAPABILITIES = ("host_axis_slices",)

#: Agent flow plugin: a real panel button calling host.create_axis_slices().
#: release() keeps host/button references so the stale-button probe can click the
#: retired widget and receive a structured stale_instance receipt instead of an
#: AttributeError.
V7_FLOW_ENTRY_SOURCE = '''# -*- coding: utf-8 -*-
from PyQt5.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.extensions.api import Plugin as BasePlugin


class Plugin(BasePlugin):
    def __init__(self):
        self.host = None
        self.panel = None
        self.button = None
        self.last_receipt = None

    def create_panel(self, host):
        self.host = host
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.addWidget(QLabel("三向切片"))
        button = QPushButton("生成三向切片")
        button.clicked.connect(self._on_click)
        layout.addWidget(button)
        self.panel = panel
        self.button = button
        return panel

    def _on_click(self):
        self.last_receipt = self.host.create_axis_slices()
        return self.last_receipt

    def create_slices(self, page_id=None, **kwargs):
        self.last_receipt = self.host.create_axis_slices(page_id, **kwargs)
        return self.last_receipt

    def release(self):
        # 保留 host 与 button 引用，便于验证旧按钮/旧实例得到过期回执。
        self.panel = None
'''

V7_FLOW_SELFTEST_SOURCE = '''# -*- coding: utf-8 -*-
import numpy as np


def run(inputs, params):
    data = np.asarray(inputs["data"], dtype=np.float64)
    low = int(params["low"])
    up = int(params["up"])
    return {"y": np.sum(data[low:up + 1], axis=0)}
'''

V7_FLOW_SELFTEST_JSON = '''{
  "schema": 1,
  "entry": "tests/selftest.py",
  "function": "run",
  "timeout": 10,
  "tests": [
    {
      "name": "sum_rows",
      "inputs": {
        "data": [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]]
      },
      "params": {"low": 0, "up": 1},
      "expected": {"y": [5.0, 7.0, 9.0]}
    }
  ]
}'''

V7_FLOW_README = "# 三向切片按钮\n\n点击面板按钮，从当前三维图生成 XY / XZ / YZ 三张切片。\n"


def v7_flow_manifest(
    plugin_id=V7_FLOW_PLUGIN_ID,
    *,
    version=V7_FLOW_PLUGIN_VERSION,
    api_version=7,
    capabilities=None,
    requires_app=None,
):
    from bandscope.app_metadata import APP_VERSION

    return manifest_payload(
        plugin_id,
        name="三向切片按钮",
        version=version,
        api_version=api_version,
        capabilities=list(V7_FLOW_CAPABILITIES if capabilities is None else capabilities),
        requires_app=requires_app if requires_app is not None else APP_VERSION,
        description="在插件卡片中放一个按钮，点击生成三向切片。",
    )


def v7_flow_files():
    return {
        "entry.py": V7_FLOW_ENTRY_SOURCE,
        "README.md": V7_FLOW_README,
        "tests/selftest.json": V7_FLOW_SELFTEST_JSON,
        "tests/selftest.py": V7_FLOW_SELFTEST_SOURCE,
    }


def install_flow_v7(root, plugin_id=V7_FLOW_PLUGIN_ID, **manifest_overrides):
    """Install the Agent-flow plugin package into an isolated extension root."""
    root = Path(root)
    manifest = v7_flow_manifest(plugin_id, **manifest_overrides)
    archive = make_plugin_archive(
        root / "staging" / f"{plugin_id}.bsplugin",
        manifest=manifest,
        entry_source=V7_FLOW_ENTRY_SOURCE,
        files={"README.md": V7_FLOW_README},
    )
    return install_package(archive, root=root, source=synthetic_source())
