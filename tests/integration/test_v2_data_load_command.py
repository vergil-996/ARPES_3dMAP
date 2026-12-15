# -*- coding: utf-8 -*-
"""R0：``builtin.data`` 经外壳命令表暴露「加载数据源」（§8 第 36 条）。

真实 KernelRuntime、临时目录、合成 4D 数据与离屏平台；不读取真实实验文件、不读真实注册表。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.services import CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.lifecycle import KernelRuntime
from tests.integration._v2_slice_support import write_synthetic_4d

COMMAND_LOAD_SOURCE = "builtin.data.load_source"


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


class DataLoadCommandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-data-load-command-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=4)
        self._tmp.cleanup()

    def _boot(self):
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}, ensure_ascii=False),
            encoding="utf-8",
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        self.assertIsNotNone(shell)
        self.assertIsNotNone(workspace)
        self.assertIsNotNone(data)
        return runtime, shell, workspace, data

    def test_command_loads_source_and_is_callable_through_plugin_proxy(self):
        runtime, shell, workspace, _data = self._boot()
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")

        receipt = shell.execute_command(
            COMMAND_LOAD_SOURCE, path=str(fixture["path"]), display_name="命令加载"
        )
        self.assertTrue(receipt.ok, receipt)
        self.assertIsNotNone(receipt.result)
        self.assertTrue(receipt.result.ok, receipt.result)
        names = [str(record.display_name) for record in workspace.list_sources()]
        self.assertIn("命令加载", names)

        # 其他插件经服务代理调用：execute_command 是冻结契约方法，代理必须放行。
        instance = runtime.active_instance("builtin.slicing")
        self.assertIsNotNone(instance)
        with caller_scope(instance.plugin_id, context=instance.context):
            proxy = instance.context.get_service(CORE_SHELL)
            second = proxy.execute_command(
                COMMAND_LOAD_SOURCE, path=str(fixture["path"]), display_name="代理加载"
            )
        self.assertTrue(second.ok, second)
        self.assertTrue(second.result.ok, second.result)
        names = [str(record.display_name) for record in workspace.list_sources()]
        self.assertIn("代理加载", names)

    def test_command_rejects_missing_path_and_missing_file_without_raising(self):
        _runtime, shell, workspace, _data = self._boot()

        empty = shell.execute_command(COMMAND_LOAD_SOURCE)
        self.assertTrue(empty.ok, empty)
        self.assertFalse(empty.result.ok)
        self.assertEqual(empty.result.code, "invalid_params")

        missing = shell.execute_command(
            COMMAND_LOAD_SOURCE, path=str(self.tmp_root / "not-there.npz")
        )
        self.assertTrue(missing.ok, missing)
        self.assertFalse(missing.result.ok)
        self.assertEqual(len(list(workspace.list_sources())), 0)

    def test_command_disappears_when_data_plugin_deactivates(self):
        runtime, shell, _workspace, _data = self._boot()
        self.assertTrue(runtime.deactivate_plugin("builtin.data"))
        process_events(self.app, rounds=2)
        gone = shell.execute_command(COMMAND_LOAD_SOURCE, path="whatever.npz")
        self.assertFalse(gone.ok)
        self.assertEqual(gone.code, "unknown_command")


if __name__ == "__main__":  # pragma: no cover - 手动运行入口
    unittest.main()
