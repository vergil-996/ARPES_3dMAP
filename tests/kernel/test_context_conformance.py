# -*- coding: utf-8 -*-
import tempfile
import unittest
from pathlib import Path

from bandscope.kernel.lifecycle import KernelRuntime
from tests.support.plugin2_harness import run_conformance

#: 共享一致性替身 run_conformance 固定用 `harness.topic` 作为事件主题，而真实内核
#: 按 R0 §8.28 只允许插件发布自身命名空间 `<plugin_id>.*`。测试适配器把该固定主题
#: 映射到插件自己的命名空间，其余语义与断言原样保留；真实内核的事件命名空间边界由
#: tests/kernel 与本文件其他用例单独覆盖。
_CONFORMANCE_LEGACY_TOPIC = "harness.topic"


def _own_namespace_topic(plugin_id: str, topic: str) -> str:
    if topic == _CONFORMANCE_LEGACY_TOPIC:
        return f"{plugin_id}.{topic}"
    return topic


class _ContextAdapter:
    def __init__(self, ctx):
        self._ctx = ctx

    def __getattr__(self, name):
        return getattr(self._ctx, name)

    def subscribe(self, event_topic, handler):
        topic = _own_namespace_topic(self._ctx.plugin_id, event_topic)
        return self._ctx.subscribe(topic, handler)

    def publish(self, event_topic, payload):
        topic = _own_namespace_topic(self._ctx.plugin_id, event_topic)
        return self._ctx.publish(topic, payload)


class _InstanceAdapter:
    def __init__(self, instance):
        self._instance = instance

    @property
    def context(self):
        return _ContextAdapter(self._instance.context)

    @property
    def active(self):
        return self._instance.active

    def deactivate(self):
        return self._instance.deactivate()


class PluginContextConformanceTests(unittest.TestCase):
    def test_real_kernel_context_passes_contract_conformance(self):
        with tempfile.TemporaryDirectory() as tmp:
            kernel = KernelRuntime(data_root=Path(tmp) / "data")

            def activate(plugin, **kwargs):
                original_activate = plugin.activate

                def wrapped_activate(ctx):
                    return original_activate(_ContextAdapter(ctx))

                plugin.activate = wrapped_activate
                return _InstanceAdapter(kernel.activate_plugin_object(plugin, **kwargs))

            try:
                problems = run_conformance(activate)
            finally:
                kernel.shutdown()
            self.assertEqual(problems, [])
            self.assertEqual(kernel.services.service_ids(), ())
            self.assertEqual(kernel.extensions.all_records(), ())
            self.assertEqual(kernel.events.subscriber_count(), 0)

    def test_context_conformance_shared_harness_itself_is_clean(self):
        from tests.support.plugin2_harness import HarnessKernel

        problems = run_conformance(
            lambda plugin, **kwargs: HarnessKernel(data_root=Path(tempfile.mkdtemp())).activate(plugin, **kwargs)
        )
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
