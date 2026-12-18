# -*- coding: utf-8 -*-
"""插件管理页跟随更新源切换：清空旧缓存、丢弃在途旧结果并从新源重取。"""
from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.shell.plugin_manager import (
    DefaultPluginAdminBackend,
    PluginManagerPage,
    UPDATE_SOURCE_CHANGED_TOPIC,
)
from bandscope.contracts.services import CORE_UPDATES


class _Disposable:
    def __init__(self, bus, topic, handler):
        self._bus = bus
        self._topic = topic
        self._handler = handler

    def release(self):
        handlers = self._bus.handlers.get(self._topic, [])
        if self._handler in handlers:
            handlers.remove(self._handler)


class _EventBus:
    def __init__(self):
        self.handlers = {}

    def subscribe(self, topic, handler):
        self.handlers.setdefault(topic, []).append(handler)
        return _Disposable(self, topic, handler)

    def publish(self, topic, payload):
        for handler in list(self.handlers.get(topic, ())):
            handler(dict(payload))


class _Ctx:
    def __init__(self, services, bus):
        self._services = dict(services)
        self.data_dir = ""
        self._bus = bus

    def get_service(self, service_id, required=False):
        return self._services.get(service_id)

    def subscribe(self, topic, handler):
        return self._bus.subscribe(topic, handler)


class _ShellStub:
    def __init__(self, ctx):
        self._ctx = ctx


class _FakeUpdates:
    def __init__(self, bus):
        self.bus = bus
        self.source = "github"
        self.calls = []
        self.on_fetch = None

    def fetch_official_catalog(self, *, installed_versions=None, refresh=True):
        source_at_start = self.source
        self.calls.append((source_at_start, bool(refresh)))
        hook = self.on_fetch
        if hook is not None:
            self.on_fetch = None
            hook()
        if source_at_start == "github":
            label = "GitHub（默认）"
            entries = [
                {
                    "plugin_id": "old.plugin",
                    "name": "旧源插件",
                    "version": "1.0.0",
                    "status": "installable",
                    "can_install": True,
                    "signed": True,
                }
            ]
        else:
            label = "MatElab 实验记录本（所内）"
            entries = [
                {
                    "plugin_id": "new.plugin",
                    "name": "新源插件",
                    "version": "2.0.0",
                    "status": "installable",
                    "can_install": True,
                    "signed": True,
                }
            ]
        return {
            "ok": True,
            "source": source_at_start,
            "source_label": label,
            "origin": "network",
            "entries": entries,
        }


class PluginManagerSourceSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.bus = _EventBus()
        self.updates = _FakeUpdates(self.bus)
        self.ctx = _Ctx({CORE_UPDATES: self.updates}, self.bus)
        self.backend = DefaultPluginAdminBackend(_ShellStub(self.ctx))
        self.page = PluginManagerPage(object(), backend=self.backend)
        self.addCleanup(self.page.shutdown)
        self.addCleanup(self.page.deleteLater)

    def _switch_source(self, source):
        self.updates.source = source
        self.bus.publish(UPDATE_SOURCE_CHANGED_TOPIC, {"source": source})

    def test_source_changed_drops_old_rows_and_refetches_new_source(self):
        self.assertEqual(self.page.catalog_table.rowCount(), 1)
        self.assertEqual(self.page.catalog_table.item(0, 0).text(), "旧源插件")
        self.assertIn("GitHub", self.page.catalog_status.text())

        self._switch_source("matelab")
        self.app.processEvents()

        self.assertEqual(self.page.catalog_table.rowCount(), 1)
        self.assertEqual(self.page.catalog_table.item(0, 0).text(), "新源插件")
        self.assertEqual(self.page.catalog_snapshot.source, "matelab")
        self.assertIn("MatElab", self.page.catalog_status.text())
        self.assertIn(("matelab", True), self.updates.calls)

    def test_in_flight_old_source_result_is_discarded_after_source_change(self):
        self._switch_source("matelab")
        self.assertEqual(self.page.catalog_table.item(0, 0).text(), "新源插件")
        # 手动刷新开始后切源：旧请求最后返回旧源条目，但不得覆盖新源列表。
        self.updates.on_fetch = lambda: self._switch_source("github")
        self.page._refresh_catalog(force=True)
        self.app.processEvents()

        self.assertEqual(self.page.catalog_table.rowCount(), 1)
        self.assertEqual(self.page.catalog_table.item(0, 0).text(), "旧源插件")
        self.assertEqual(self.page.catalog_snapshot.source, "github")
        self.assertIn("GitHub", self.page.catalog_status.text())

    def test_shutdown_releases_source_change_subscription(self):
        self.page.shutdown()
        before = len(self.updates.calls)
        self._switch_source("matelab")
        self.assertEqual(len(self.updates.calls), before)
        self.assertEqual(self.page.catalog_table.item(0, 0).text(), "旧源插件")


if __name__ == "__main__":
    unittest.main()
