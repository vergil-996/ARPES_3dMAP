# -*- coding: utf-8 -*-
"""外部插件外壳命令重注册：外壳提供者变化后，订阅 kernel 事件补注册命令。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from bandscope.contracts.plugin import BandScopePlugin, Disposable
from bandscope.contracts.services import CORE_SHELL, EVENT_KERNEL_PLUGIN_ACTIVATED
from tests.support.plugin2_harness import HarnessKernel

EXPECTED_COMMANDS = {
    "flat_band_opacity": ("flat_band_opacity:set_state", "flat_band_opacity:clear"),
    "integral_demo": ("integral_demo:analyze", "integral_demo:cancel"),
    "edc_waterfall": ("edc_waterfall:create",),
    "voxel_swarm_intro": ("voxel_swarm_intro:set_params", "voxel_swarm_intro:clear_overlays"),
}


class _FakeShell:
    def __init__(self):
        self.commands = {}
        self.registered = []

    def register_command(self, command_id, title, handler, *, shortcut="", when=None):
        self.commands[command_id] = handler
        self.registered.append(command_id)
        return Disposable(lambda: self.commands.pop(command_id, None), label=command_id)


class _ShellProvider(BandScopePlugin):
    def __init__(self, shell):
        self.shell = shell
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx
        ctx.register_service(CORE_SHELL, self.shell, version="2.0")

    def deactivate(self):
        self.ctx = None


def _plugin_for(plugin_id):
    from plugins.edc_waterfall.entry import EdcWaterfallPlugin
    from plugins.flat_band_opacity.entry import FlatBandOpacityPlugin
    from plugins.integral_demo.entry import IntegralDemoPlugin
    from plugins.voxel_swarm_intro.entry import VoxelSwarmIntroPlugin

    return {
        "flat_band_opacity": FlatBandOpacityPlugin,
        "integral_demo": IntegralDemoPlugin,
        "edc_waterfall": EdcWaterfallPlugin,
        "voxel_swarm_intro": VoxelSwarmIntroPlugin,
    }[plugin_id]()


class CommandReregistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_commands_are_registered_on_new_shell_after_kernel_activation_event(self):
        for plugin_id, expected in EXPECTED_COMMANDS.items():
            with self.subTest(plugin_id=plugin_id):
                kernel = HarnessKernel()
                shell1 = _FakeShell()
                seed1 = _ShellProvider(shell1)
                seed_instance1 = kernel.activate(seed1, plugin_id="seed.shell", version="2.0.0")
                plugin_instance = kernel.activate(
                    _plugin_for(plugin_id), plugin_id=plugin_id, version="2.0.0"
                )
                try:
                    for command_id in expected:
                        self.assertIn(command_id, shell1.commands, plugin_id)
                    seed_instance1.deactivate()
                    shell2 = _FakeShell()
                    seed2 = _ShellProvider(shell2)
                    kernel.activate(seed2, plugin_id="seed.shell", version="2.0.0")
                    seed2.ctx.publish(EVENT_KERNEL_PLUGIN_ACTIVATED, {"plugin_id": "seed.shell"})
                    for command_id in expected:
                        self.assertIn(command_id, shell2.commands, plugin_id)
                        self.assertNotIn(command_id, shell1.commands, plugin_id)
                finally:
                    plugin_instance.deactivate()
                for command_id in expected:
                    self.assertNotIn(command_id, shell2.commands, plugin_id)


if __name__ == "__main__":
    unittest.main()
