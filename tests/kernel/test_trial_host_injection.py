# -*- coding: utf-8 -*-
"""宿主试用注入必须封口：插件拿到的只能是五个试用操作，不得拿到活的 ``KernelRuntime``。

对应 Merge Gate 4 首轮审查 B2：直接注入 ``TrialManager`` 会经其公开的 ``.kernel``
把内核实例暴露给插件，绕过契约白名单与 ``not_authorized`` 边界。
"""
import tempfile
import unittest
from pathlib import Path

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.kernel.lifecycle import KernelRuntime


class _Binder(BandScopePlugin):
    def __init__(self) -> None:
        self.injected = None
        self.calls = 0

    def activate(self, ctx) -> None:  # noqa: D401 - 测试替身
        pass

    def deactivate(self) -> None:
        pass

    def bind_trial_manager(self, manager):
        self.injected = manager
        self.calls += 1
        return True


class _Thrower(BandScopePlugin):
    def activate(self, ctx) -> None:
        pass

    def deactivate(self) -> None:
        pass

    def bind_trial_manager(self, manager):
        raise RuntimeError("boom")


class TrialHostInjectionTests(unittest.TestCase):
    def test_injected_host_exposes_only_trial_operations(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                binder = _Binder()
                kernel.activate_plugin_object(binder, plugin_id="probe.trial_binder")
                host = binder.injected
                self.assertIsNotNone(host)
                self.assertEqual(binder.calls, 1)
                public = sorted(name for name in dir(host) if not name.startswith("_"))
                self.assertEqual(public, ["end", "load", "reload", "restore_previous", "status"])
                self.assertFalse(hasattr(host, "kernel"))
                self.assertFalse(hasattr(host, "end_all"))
                for name in public:
                    self.assertTrue(callable(getattr(host, name)), name)

                # 热重载路径同样注入封口门面。
                kernel.reload_plugin("probe.trial_binder", plugin=_Binder())
                self.assertEqual(binder.calls, 1)
            finally:
                kernel.shutdown()

    def test_binding_failure_does_not_break_activation(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")
            try:
                instance = kernel.activate_plugin_object(_Thrower(), plugin_id="probe.trial_thrower")
                self.assertTrue(instance.active)
            finally:
                kernel.shutdown()


if __name__ == "__main__":  # pragma: no cover - 手动运行入口
    unittest.main()
