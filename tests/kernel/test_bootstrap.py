# -*- coding: utf-8 -*-
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from bandscope.kernel import bootstrap
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.recovery import RecoveryManager

REPO_ROOT = Path(__file__).resolve().parents[2]


def make_empty_bundled_root(tmp: Path) -> Path:
    root = tmp / "builtin"
    root.mkdir(parents=True, exist_ok=True)
    product = {
        "manifest_version": 2,
        "product": "BandScope",
        "contracts_version": "2.0-rc1",
        "target_app_version": "2.0.0",
        "core_services": [],
        "bundled_plugins": [],
    }
    (root / "product_manifest.json").write_text(json.dumps(product), encoding="utf-8")
    return root


def _parse_last_json(stdout: str):
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    raise AssertionError(f"未找到 JSON 输出：{stdout!r}")


class BootstrapTests(unittest.TestCase):
    def test_offscreen_module_startup_does_not_hang_and_zero_residual(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            builtin_root = make_empty_bundled_root(base)
            data_root = base / "data"
            env = dict(os.environ)
            env["QT_QPA_PLATFORM"] = "offscreen"
            env["PYTHONIOENCODING"] = "utf-8"
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "bandscope.kernel.bootstrap",
                    "--smoke",
                    "--data-root",
                    str(data_root),
                    "--bundled-root",
                    str(builtin_root),
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, msg=result.stderr[-2000:])
            payload = _parse_last_json(result.stdout)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["safe_mode"])
            self.assertEqual(payload["activated"], [])
            self.assertFalse((data_root / "kernel" / "boot_sentinel.json").exists())

            # 未加 --smoke，但在 QT_QPA_PLATFORM=offscreen 下同样不挂起。
            result2 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "bandscope.kernel.bootstrap",
                    "--data-root",
                    str(data_root),
                    "--bundled-root",
                    str(builtin_root),
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(result2.returncode, 0, msg=result2.stderr[-2000:])
            self.assertTrue(_parse_last_json(result2.stdout)["ok"])

    def test_agent_mcp_split_does_not_import_qt(self):
        code = (
            "import sys\n"
            "from bandscope.kernel import bootstrap\n"
            "seen = {}\n"
            "bootstrap.register_agent_mcp_handler(lambda target: (seen.setdefault('target', target), 0)[1])\n"
            "rc = bootstrap.main(['--agent-mcp', 'sock-42'])\n"
            "if rc != 0 or seen.get('target') != 'sock-42' or 'PyQt5' in sys.modules:\n"
            "    print('FAIL', rc, seen, 'PyQt5' in sys.modules)\n"
            "    sys.exit(1)\n"
            "print('OK')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr[-2000:] + result.stdout)
        self.assertIn("OK", result.stdout)

        default_code = (
            "import sys\n"
            "from bandscope.kernel import bootstrap\n"
            "rc = bootstrap.main(['--agent-mcp', 'sock-42'])\n"
            "sys.exit(0 if rc == 2 and 'PyQt5' not in sys.modules else 1)\n"
        )
        default_result = subprocess.run(
            [sys.executable, "-c", default_code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(default_result.returncode, 0, msg=(default_result.stderr or "")[-2000:])

    def test_start_py_routes_agent_mcp_and_kernel_bootstrap(self):
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["PYTHONIOENCODING"] = "utf-8"
        # 非法目标名：2.0 桥接直接拒绝（退出码 2），不创建 QApplication。
        bad = subprocess.run(
            [sys.executable, "start.py", "--agent-mcp", "not-a-bridge"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(bad.returncode, 2, msg=(bad.stderr or "")[-2000:] + bad.stdout)
        # 正常路径：start.py 走微内核引导。
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            builtin_root = make_empty_bundled_root(base)
            ok = subprocess.run(
                [
                    sys.executable,
                    "start.py",
                    "--smoke",
                    "--data-root",
                    str(base / "data"),
                    "--bundled-root",
                    str(builtin_root),
                ],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
        self.assertEqual(ok.returncode, 0, msg=(ok.stderr or "")[-2000:])
        payload = _parse_last_json(ok.stdout)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["safe_mode"])

    def test_safe_recovery_window_shows_diagnostics_and_resets(self):
        from PyQt5 import QtWidgets

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self.assertIsNotNone(app)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            runtime = KernelRuntime(data_root=base / "data")
            try:
                state_dir = runtime.state_dir
                RecoveryManager(state_dir).write_boot_sentinel([("core.canvas", "builtin.canvas_alt")])
                runtime.recovery.quarantine_provider("core.canvas", "builtin.canvas_alt", source="runtime_fatal", error_message="boom")
                runtime.recovery.add_notice("warning", "测试恢复通知")
                window = bootstrap.build_safe_recovery_window("启动失败摘要", runtime)
                self.assertEqual(window.objectName(), "bandscope_safe_recovery_window")
                log_view = window.findChild(QtWidgets.QPlainTextEdit, "safe_recovery_diagnostics")
                self.assertIsNotNone(log_view)
                self.assertIn("启动失败摘要", log_view.toPlainText())
                self.assertIn("测试恢复通知", log_view.toPlainText())
                label = window.findChild(QtWidgets.QLabel, "safe_recovery_title")
                button = window.findChild(QtWidgets.QPushButton, "safe_recovery_reset_button")
                disable_ext_button = window.findChild(QtWidgets.QPushButton, "safe_recovery_disable_external_button")
                self.assertIsNotNone(label)
                self.assertIsNotNone(button)
                self.assertIsNotNone(disable_ext_button)
                self.assertEqual(
                    len(window.findChildren(QtWidgets.QAbstractButton)),
                    2,
                    "最小安全窗口应包含重置核心提供者与停用全部外部插件两个按钮",
                )
                button.click()
                self.assertIn("已重置", label.text())
                self.assertFalse((state_dir / "boot_sentinel.json").exists())
                self.assertFalse((state_dir / "quarantine.json").exists())
                window.close()
            finally:
                runtime.shutdown()

    def test_bind_main_window_exit_closes_remaining_windows_and_quits(self):
        from PyQt5 import QtCore, QtWidgets

        app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            runtime = KernelRuntime(data_root=Path(tmp) / "data")
            extra_window = QtWidgets.QDialog()
            extra_window.show()
            app.processEvents()
            self.assertTrue(extra_window.isVisible())
            sub = bootstrap._bind_main_window_exit(app, runtime)
            timed_out = False

            def _fail_timeout() -> None:
                nonlocal timed_out
                timed_out = True
                app.quit()

            guard = QtCore.QTimer()
            guard.setSingleShot(True)
            guard.timeout.connect(_fail_timeout)
            guard.start(3000)
            try:
                QtCore.QTimer.singleShot(
                    0,
                    lambda: runtime.events.publish(
                        bootstrap.EVENT_SHELL_WINDOW_CLOSING,
                        {"reason": "main_window_closed"},
                    ),
                )
                rc = app.exec_()
                self.assertFalse(timed_out, "主窗口关闭事件未触发 Qt 事件循环退出")
                self.assertEqual(rc, 0)
                self.assertFalse(extra_window.isVisible())
            finally:
                guard.stop()
                if sub is not None:
                    sub.release()
                extra_window.close()
                extra_window.deleteLater()
                runtime.shutdown()


if __name__ == "__main__":
    unittest.main()
