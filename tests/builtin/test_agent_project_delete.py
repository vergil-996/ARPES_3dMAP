# -*- coding: utf-8 -*-
"""回归测试：「制作的插件」右键删除工程及可选联动卸载已安装插件。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtWidgets

from bandscope.builtin.agent.dialog import AgentDialog, _PROJECT_ID_ROLE, _PROJECT_KIND_ROLE
from bandscope.builtin.agent.tools import toolset
from bandscope.builtin.shell.service import ShellService
from bandscope.contracts.errors import NotAuthorizedError
from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.projects import REVISIONS_DIRNAME

from tests.builtin.test_agent_support import write_probe_project
from tests.builtin.test_agent_window_phase5 import Phase5AgentCase


class _FakeReceipt:
    def __init__(self, ok: bool, result: Any = None, message: str = "") -> None:
        self.ok = ok
        self.result = result
        self.message = message


class _FakeShell:
    def __init__(
        self,
        *,
        installed: Dict[str, Dict[str, Any]] | None = None,
        uninstall_result: Dict[str, Any] | None = None,
    ) -> None:
        self.installed: Dict[str, Dict[str, Any]] = dict(installed or {})
        self.uninstall_result = uninstall_result
        self.commands: List[tuple[str, Dict[str, Any]]] = []

    def execute_command(self, command_id: str, **kwargs: Any) -> _FakeReceipt:
        self.commands.append((command_id, dict(kwargs)))
        if command_id == "builtin.shell:project_versions":
            ids = kwargs.get("project_ids") or ()
            return _FakeReceipt(True, {
                pid: str(self.installed[pid].get("version") or "")
                for pid in ids
                if pid in self.installed
            })
        if command_id == "builtin.shell:project_installed_info":
            pid = str(kwargs.get("project_id") or "")
            entry = self.installed.get(pid)
            if entry is None:
                return _FakeReceipt(True, {"installed": False, "plugin_id": pid})
            return _FakeReceipt(True, dict(entry))
        if command_id == "builtin.shell:review_project_uninstall":
            pid = str(kwargs.get("project_id") or "")
            if self.uninstall_result is not None:
                res = dict(self.uninstall_result)
                if res.get("ok"):
                    self.installed.pop(pid, None)
                return _FakeReceipt(True, res)
            self.installed.pop(pid, None)
            return _FakeReceipt(True, {"ok": True, "error_code": "", "message": "已卸载"})
        return _FakeReceipt(False, None, f"unknown command: {command_id}")


class _FakeTrialManager:
    def __init__(self, active_ids: set[str] | None = None) -> None:
        self.active_ids = set(active_ids or ())
        self.ended: List[str] = []

    def status(self, plugin_id: str | None = None) -> Any:
        if plugin_id is None:
            return [{"plugin_id": pid, "active": True} for pid in sorted(self.active_ids)]
        return {
            "plugin_id": plugin_id,
            "active": plugin_id in self.active_ids,
            "working_copy": f"copy/{plugin_id}" if plugin_id in self.active_ids else "",
        }

    def end(self, plugin_id: str) -> Dict[str, Any]:
        self.ended.append(plugin_id)
        was = plugin_id in self.active_ids
        self.active_ids.discard(plugin_id)
        return {"ok": was, "code": "" if was else "plugin_not_loaded", "message": ""}


class _FakeAdminBackend:
    def __init__(self, items: List[Any], uninstall_ok: bool = True) -> None:
        self.items = list(items)
        self.uninstall_ok = uninstall_ok
        self.uninstalled: List[str] = []

    def list_installed(self) -> List[Any]:
        return list(self.items)

    def uninstall(self, plugin_id: str) -> Any:
        self.uninstalled.append(plugin_id)
        if self.uninstall_ok:
            return SimpleNamespace(ok=True, code="", message="已卸载")
        return SimpleNamespace(ok=False, code="activation_failed", message="停用失败")


class AgentProjectDeleteTests(Phase5AgentCase):
    def _setup_project(self, project_id: str = "probe.delete.demo") -> Path:
        self.ar.set_authorization_level("always")
        write_probe_project(self.ar, project_id=project_id)
        folder = self.ar.projects.project_dir(project_id)
        self.assertTrue(folder.is_dir())
        return folder

    def test_no_delete_project_tool_exposed_to_model(self) -> None:
        names = set(toolset(work_mode="authoring").keys())
        self.assertNotIn("delete_project", names)
        self.assertNotIn("remove_project", names)
        self.assertNotIn("uninstall_project", names)

    def test_service_remove_project_cleans_dir_revisions_index_and_trial(self) -> None:
        pid = "probe.service.clean"
        folder = self._setup_project(pid)
        revs = self.ar.projects.root / REVISIONS_DIRNAME / pid
        self.assertTrue(revs.is_dir())
        fake_trial = _FakeTrialManager({pid})
        self.ar.projects.trial.bind(fake_trial)
        self.ar.projects.reports[pid] = SimpleNamespace(passed=True, content_sha256="abc")

        res = self.ar.projects.remove_project(pid)
        self.assertTrue(res["ok"], res)
        self.assertFalse(folder.exists())
        self.assertFalse(revs.exists())
        self.assertEqual(fake_trial.ended, [pid])
        self.assertNotIn(pid, self.ar.projects.reports)

        missing = self.ar.projects.remove_project(pid)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error_code"], "not_found")

    def test_context_menu_and_cancel_delete_keeps_project(self) -> None:
        pid = "probe.menu.cancel"
        folder = self._setup_project(pid)
        group = self.ar.project_groups.create_group("测试组")
        self.assertTrue(self.ar.project_groups.assign_project(pid, group["id"]))
        dialog = self.make_dialog()

        row = next(r for r in dialog._recent_rows if r["project"]["project_id"] == pid)
        rect = dialog.project_tree.visualItemRect(row["item"])
        menu = dialog._project_menu_for(rect.center())
        labels = [a.text() for a in menu.actions() if a.text()]
        self.assertIn("删除工程…", labels)

        with mock.patch.object(dialog, "_confirm_delete_project", return_value=(False, False)):
            ok = dialog._request_delete_project(pid)
        self.assertFalse(ok)
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.ar.project_groups.group_of(pid), group["id"])

    def test_delete_project_only_keeps_installed_and_session(self) -> None:
        pid = "probe.delete.only"
        folder = self._setup_project(pid)
        fake_shell = _FakeShell(installed={
            pid: {
                "installed": True,
                "plugin_id": pid,
                "name": "Demo",
                "version": "1.2.3",
                "origin": PluginOrigin.LOCAL_UNSIGNED.value,
                "source_label": "本地未验证",
                "removable": True,
                "allow_project_uninstall": True,
            }
        })
        self.ar.shell = fake_shell
        group = self.ar.project_groups.create_group("保留组")
        self.ar.project_groups.assign_project(pid, group["id"])
        session = self.ar.create_session("绑定工程的会话", work_mode="authoring", activate=True, persist=True)

        dialog = self.make_dialog()
        self.assertTrue(dialog.controller.set_project(pid))
        with mock.patch.object(dialog, "_confirm_delete_project", return_value=(True, False)):
            ok = dialog._request_delete_project(pid)
        self.assertTrue(ok)
        self.assertFalse(folder.exists())
        self.assertEqual(self.ar.project_groups.group_of(pid), "")
        self.assertIn(pid, fake_shell.installed)
        self.assertFalse(any(cmd == "builtin.shell:review_project_uninstall" for cmd, _ in fake_shell.commands))
        self.assertIsNotNone(self.ar.sessions_store.load(session.id))
        self.assertFalse(dialog.controller.session.project_id)

    def test_delete_project_and_uninstall_success(self) -> None:
        pid = "probe.delete.both"
        folder = self._setup_project(pid)
        fake_trial = _FakeTrialManager({pid})
        self.ar.projects.trial.bind(fake_trial)
        fake_shell = _FakeShell(installed={
            pid: {
                "installed": True,
                "plugin_id": pid,
                "name": "Demo",
                "version": "1.0.0",
                "origin": PluginOrigin.LOCAL_UNSIGNED.value,
                "source_label": "本地未验证",
                "removable": True,
                "allow_project_uninstall": True,
            }
        })
        self.ar.shell = fake_shell
        dialog = self.make_dialog()

        with mock.patch.object(dialog, "_confirm_delete_project", return_value=(True, True)):
            ok = dialog._request_delete_project(pid)
        self.assertTrue(ok)
        self.assertFalse(folder.exists())
        self.assertNotIn(pid, fake_shell.installed)
        self.assertEqual(fake_trial.ended, [pid])
        self.assertTrue(any(cmd == "builtin.shell:review_project_uninstall" for cmd, _ in fake_shell.commands))

    def test_delete_project_aborts_when_uninstall_declined_or_failed(self) -> None:
        pid = "probe.delete.abort"
        folder = self._setup_project(pid)
        info = {
            "installed": True,
            "plugin_id": pid,
            "name": "Demo",
            "version": "1.0.0",
            "origin": PluginOrigin.LOCAL_UNSIGNED.value,
            "source_label": "本地未验证",
            "removable": True,
            "allow_project_uninstall": True,
        }
        # 1) 用户在外壳确认框取消卸载
        self.ar.shell = _FakeShell(
            installed={pid: info},
            uninstall_result={"ok": False, "error_code": "declined", "message": "已取消卸载。"},
        )
        dialog = self.make_dialog()
        with mock.patch.object(dialog, "_confirm_delete_project", return_value=(True, True)):
            ok = dialog._request_delete_project(pid)
        self.assertFalse(ok)
        self.assertTrue(folder.is_dir())
        self.assertEqual(dialog._last_hint_code, "project_delete_cancelled")

        # 2) 外壳卸载失败
        self.ar.shell = _FakeShell(
            installed={pid: info},
            uninstall_result={"ok": False, "error_code": "activation_failed", "message": "停用失败"},
        )
        with mock.patch.object(dialog, "_confirm_delete_project", return_value=(True, True)), \
             mock.patch.object(QtWidgets.QMessageBox, "warning") as warn:
            ok = dialog._request_delete_project(pid)
        self.assertFalse(ok)
        self.assertTrue(folder.is_dir())
        warn.assert_called_once()

    def test_confirm_dialog_checkbox_states_for_origin(self) -> None:
        dialog = self.make_dialog()

        def _capture_box(installed_info: Dict[str, Any], *, check_it: bool = False):
            seen: Dict[str, Any] = {}

            clicked: Dict[str, Any] = {"btn": None}

            def _exec(box: QtWidgets.QMessageBox) -> int:
                cb = box.checkBox()
                seen["checkbox"] = cb
                if cb is not None:
                    seen["default_checked"] = cb.isChecked()
                    seen["enabled"] = cb.isEnabled()
                    if check_it and cb.isEnabled():
                        cb.setChecked(True)
                seen["informative"] = box.informativeText()
                for btn in box.buttons():
                    if btn.text() == "删除":
                        clicked["btn"] = btn
                        break
                return 0

            with mock.patch.object(QtWidgets.QMessageBox, "exec_", _exec), \
                 mock.patch.object(QtWidgets.QMessageBox, "clickedButton", lambda _self: clicked["btn"]):
                result = dialog._confirm_delete_project(
                    "probe.origin", "OriginDemo", installed_info=installed_info
                )
            return result, seen

        # 官方签名：复选框禁用且不可勾选
        (confirmed, uninstall), seen = _capture_box({
            "installed": True,
            "version": "2.0.0",
            "origin": PluginOrigin.OFFICIAL_SIGNED.value,
            "source_label": "官方已验证",
            "removable": True,
            "allow_project_uninstall": False,
        }, check_it=True)
        self.assertTrue(confirmed)
        self.assertFalse(uninstall)
        self.assertIsNotNone(seen["checkbox"])
        self.assertFalse(seen["default_checked"])
        self.assertFalse(seen["enabled"])
        self.assertIn("官方已验证", seen["informative"])

        # 本地未验证：默认未勾选，但允许用户勾选
        (confirmed2, uninstall2), seen2 = _capture_box({
            "installed": True,
            "version": "1.0.0",
            "origin": PluginOrigin.LOCAL_UNSIGNED.value,
            "source_label": "本地未验证",
            "removable": True,
            "allow_project_uninstall": True,
        }, check_it=True)
        self.assertTrue(confirmed2)
        self.assertTrue(uninstall2)
        self.assertFalse(seen2["default_checked"])
        self.assertTrue(seen2["enabled"])


class ShellProjectUninstallCommandTests(unittest.TestCase):
    def _make_shell_service(self, backend: _FakeAdminBackend) -> ShellService:
        ctx = SimpleNamespace(logger=None, data_dir=None)
        svc = ShellService(ctx)
        svc._window = None
        svc.plugin_admin = lambda: backend  # type: ignore[method-assign]
        return svc

    def test_only_agent_caller_allowed(self) -> None:
        svc = self._make_shell_service(_FakeAdminBackend([]))
        with caller_scope("builtin.workspace"):
            with self.assertRaises(NotAuthorizedError):
                svc._command_project_installed_info("probe.a")
            with self.assertRaises(NotAuthorizedError):
                svc._command_review_project_uninstall("probe.a")

    def test_installed_info_and_origin_protection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bandscope-shell-del-") as tmp:
            data_dir = Path(tmp)
            pid = "probe.official"
            (data_dir / "projects" / pid).mkdir(parents=True)
            item = SimpleNamespace(
                plugin_id=pid,
                name="OfficialDemo",
                version="2.1.0",
                origin=PluginOrigin.OFFICIAL_SIGNED.value,
                source_label="官方已验证",
                removable=True,
            )
            backend = _FakeAdminBackend([item])
            svc = self._make_shell_service(backend)
            agent_ctx = SimpleNamespace(data_dir=data_dir)
            with caller_scope("builtin.agent", context=agent_ctx):
                info = svc._command_project_installed_info(pid)
                self.assertTrue(info["installed"])
                self.assertFalse(info["allow_project_uninstall"])
                res = svc._command_review_project_uninstall(pid)
                self.assertFalse(res["ok"])
                self.assertEqual(res["error_code"], "origin_protected")
                self.assertEqual(backend.uninstalled, [])

    def test_local_unsigned_uninstall_requires_shell_confirmation_and_project_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bandscope-shell-del-") as tmp:
            data_dir = Path(tmp)
            pid = "probe.local"
            item = SimpleNamespace(
                plugin_id=pid,
                name="LocalDemo",
                version="0.3.0",
                origin=PluginOrigin.LOCAL_UNSIGNED.value,
                source_label="本地未验证",
                removable=True,
            )
            backend = _FakeAdminBackend([item])
            svc = self._make_shell_service(backend)
            agent_ctx = SimpleNamespace(data_dir=data_dir)

            # 工程目录不存在时拒绝
            with caller_scope("builtin.agent", context=agent_ctx):
                missing = svc._command_review_project_uninstall(pid)
            self.assertFalse(missing["ok"])
            self.assertEqual(missing["error_code"], "not_found")
            self.assertEqual(backend.uninstalled, [])

            # 创建真实工程目录后，选 No 不卸载，选 Yes 卸载
            (data_dir / "projects" / pid).mkdir(parents=True)
            with caller_scope("builtin.agent", context=agent_ctx):
                with mock.patch.object(QtWidgets.QMessageBox, "question", return_value=QtWidgets.QMessageBox.No):
                    declined = svc._command_review_project_uninstall(pid)
                self.assertFalse(declined["ok"])
                self.assertEqual(declined["error_code"], "declined")
                self.assertEqual(backend.uninstalled, [])

                with mock.patch.object(QtWidgets.QMessageBox, "question", return_value=QtWidgets.QMessageBox.Yes):
                    done = svc._command_review_project_uninstall(pid)
                self.assertTrue(done["ok"])
                self.assertEqual(backend.uninstalled, [pid])


if __name__ == "__main__":
    unittest.main()
