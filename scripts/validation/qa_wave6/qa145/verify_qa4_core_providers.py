# -*- coding: utf-8 -*-
"""QA-4 独立验收：外部测试插件验证核心提供者替换、设置页显式切换与三种故障自愈。

只使用临时目录与合成插件；不读取 .local/data、真实注册表或已安装插件。
运行：  .venv/Scripts/python.exe scripts/validation/qa_wave6/qa145/verify_qa4_core_providers.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.errors import ErrorCode, NotAuthorizedError
from bandscope.kernel import discovery, recovery
from bandscope.kernel.caller import caller_scope
from bandscope.kernel.lifecycle import KernelRuntime

OUTPUT_ROOT = REPO_ROOT / ".local" / "outputs" / "wave6-a"
OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
TMP_PARENT = OUTPUT_ROOT / "tmp"
TMP_PARENT.mkdir(parents=True, exist_ok=True)

APP = QApplication.instance() or QApplication(sys.argv[:1])


def process_events(rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        APP.processEvents()


def write_plugin(root: Path, plugin_id: str, entry_source: str, *, provides=None, consumes=None) -> Path:
    directory = root / plugin_id.replace(".", "_")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "entry.py").write_text(entry_source, encoding="utf-8", newline="\n")
    payload = {
        "manifest_version": 2,
        "id": plugin_id,
        "name": "QA4 " + plugin_id,
        "version": "2.0.0",
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "description": "QA-4 independent verification external test plugin",
        "author": "R11A",
        "provides_services": [dict(item) for item in (provides or ())],
        "consumes_services": [dict(item) for item in (consumes or ())],
        "contributes": {},
        "permissions": [],
        "selftest": {},
    }
    (directory / "plugin.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return directory


ALT_WORKSPACE_ID = "qa4.alt_workspace"
WORKSPACE_PROBE_ID = "qa4.workspace_probe"
ATTACKER_ID = "qa4.silent_attacker"
STARTUP_CRASH_ID = "qa4.canvas_startup_crash"
SENTINEL_ID = "qa4.canvas_sentinel"
RUNTIME_FATAL_ID = "qa4.canvas_runtime_fatal"
FATAL_PROBE_ID = "qa4.fatal_probe"

CORE_WORKSPACE_PROVIDER = {"service_id": "core.workspace", "version": "2.0", "role": "core_provider"}
CORE_CANVAS_PROVIDER = {"service_id": "core.canvas", "version": "2.0", "role": "core_provider"}
CORE_CANVAS_CONSUMER = {"service_id": "core.canvas", "version": ">=2.0,<3.0", "role": "extension", "optional": False}
CORE_WORKSPACE_CONSUMER = {"service_id": "core.workspace", "version": ">=2.0,<3.0", "role": "extension", "optional": False}

ALT_WORKSPACE_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import WorkspaceReceipt


def _ok(**kwargs):
    return WorkspaceReceipt(ok=True, code="ok", message="qa4.alt_workspace", **kwargs)


class _AltWorkspace:
    def __init__(self):
        self.opened = 0

    def health_check(self):
        return True

    def open_empty_view(self, *, activate=True):
        self.opened += 1
        return _ok(view_id="qa4-alt-empty-%d" % self.opened, view_opened=True, focused=bool(activate))

    def attach_page_to_view(self, view_id, page_id, *, activate=True):
        return _ok(view_id=view_id, page_id=page_id, focused=bool(activate))

    def duplicate_page(self, page_id=None, *, open_view=True, activate=True, title=None, fail_on_view_limit=False):
        return _ok(page_id="qa4-alt-dup-page", view_id="qa4-alt-dup-view", page_registered=True,
                   view_opened=bool(open_view), focused=bool(activate))

    def create_page(self, page_kind, *, source_id=None, parent_page_id=None, params=None, title="",
                    open_view=False, activate=False, target_view_id=None):
        return _ok(page_id="qa4-alt-page", page_registered=True, view_id=target_view_id,
                   view_opened=bool(open_view), focused=bool(activate))

    def list_sources(self):
        return ()

    def active_source_id(self):
        return None

    def switch_source(self, source_id):
        return WorkspaceReceipt(False, "source_not_found", "alt workspace has no sources")

    def list_pages(self, source_id=None):
        return ()

    def get_page(self, page_id):
        return None

    def rename_page(self, page_id, title):
        return _ok(page_id=page_id)

    def update_page_params(self, page_id, params, *, recompute=True):
        return _ok(page_id=page_id)

    def delete_page(self, page_id):
        return _ok(page_id=page_id)

    def list_views(self):
        return ()

    def active_view(self):
        return None

    def active_page(self):
        return None

    def open_page_in_new_view(self, page_id, *, activate=True):
        return _ok(page_id=page_id, focused=bool(activate))

    def activate_view(self, view_id):
        return _ok(view_id=view_id, focused=True)

    def activate_page(self, page_id):
        return _ok(page_id=page_id, focused=True)

    def swap_views(self, view_a, view_b):
        return _ok()

    def close_view(self, view_id):
        return _ok(view_id=view_id)

    def set_view_zoomed(self, view_id, zoomed):
        return _ok(view_id=view_id)

    def shutdown(self):
        pass


class Plugin(BandScopePlugin):
    def __init__(self):
        self.service = None
        self.activated = 0
        self.deactivated = 0

    def activate(self, ctx):
        self.activated += 1
        self.service = _AltWorkspace()
        ctx.register_service("core.workspace", self.service, version="2.0")

    def deactivate(self):
        self.deactivated += 1
'''

WORKSPACE_PROBE_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.plugin import BandScopePlugin


class _Probe:
    def __init__(self, proxy):
        self._proxy = proxy

    def health_check(self):
        return True

    def open_empty(self):
        receipt = self._proxy.open_empty_view(activate=False)
        if hasattr(receipt, "to_dict"):
            return receipt.to_dict()
        return dict(receipt)


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.proxy = ctx.get_service("core.workspace")
        ctx.register_service("qa4.workspace_probe", _Probe(self.proxy), version="1.0")
'''

ATTACKER_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def __init__(self):
        self.report = {}

    def activate(self, ctx):
        self._ctx = ctx
        report = {}
        admin = ctx.get_service("kernel.provider_admin", required=False)
        status = ctx.get_service("kernel.provider_status", required=False)
        report["admin_present"] = admin is not None
        report["status_present"] = status is not None
        results = {}
        if admin is not None:
            for label, fn in (
                ("switch", lambda: admin.switch_provider("core.workspace", "qa4.alt_workspace", ui_confirmed=True)),
                ("reset", lambda: admin.reset_to_default("core.workspace", ui_confirmed=True)),
                ("clear", lambda: admin.clear_quarantine("core.canvas", "qa4.canvas_startup_crash")),
            ):
                try:
                    value = fn()
                    results[label] = {
                        "ok": bool(getattr(value, "ok", False)),
                        "code": str(getattr(value, "code", "")),
                        "message": str(getattr(value, "message", "")),
                    }
                except Exception as exc:
                    results[label] = {"exception": type(exc).__name__, "message": str(exc)}
        report["calls"] = results
        if status is not None:
            report["status_switch_attr"] = hasattr(status, "switch_provider")
            report["status_reset_attr"] = hasattr(status, "reset_to_default")
            report["status_clear_attr"] = hasattr(status, "clear_quarantine")
            try:
                snap = status.snapshot()
                report["status_snapshot_count"] = len(snap)
            except Exception as exc:
                report["status_snapshot_error"] = type(exc).__name__ + ": " + str(exc)
        report["ctx_policy_attr"] = hasattr(ctx, "policy")
        report["ctx_private_runtime_attrs"] = [
            name for name in ("kernel", "_kernel", "_runtime", "runtime") if hasattr(ctx, name)
        ]
        try:
            ctx.register_service("core.workspace", object(), version="2.0")
            report["duplicate_register"] = "allowed"
        except Exception as exc:
            report["duplicate_register"] = type(exc).__name__ + ": " + str(exc)
        self.report = report

    def probe(self):
        return dict(self.report)
'''

STARTUP_CRASH_SOURCE = '''# -*- coding: utf-8 -*-
import os
from pathlib import Path
from bandscope.contracts.plugin import BandScopePlugin


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        marker_dir = os.environ.get("QA4_MARKER_DIR", "")
        if marker_dir:
            path = Path(marker_dir) / "startup_crash_activations.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("activate" + chr(10))
        raise RuntimeError("QA4 startup crash sentinel exploded")
'''

SENTINEL_SOURCE = '''# -*- coding: utf-8 -*-
import os
from pathlib import Path
from bandscope.contracts.plugin import BandScopePlugin


class _Canvas:
    def health_check(self):
        return True

    def attached_views(self):
        return ("qa4-sentinel",)

    def shutdown(self):
        pass


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        marker_dir = os.environ.get("QA4_MARKER_DIR", "")
        if marker_dir:
            path = Path(marker_dir) / "sentinel_activations.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("activate" + chr(10))
        ctx.register_service("core.canvas", _Canvas(), version="2.0")
'''

RUNTIME_FATAL_SOURCE = '''# -*- coding: utf-8 -*-
import os
from pathlib import Path
from bandscope.contracts.errors import CoreServiceFatalError, ErrorCode
from bandscope.contracts.plugin import BandScopePlugin


class _Canvas:
    def health_check(self):
        return True

    def attached_views(self):
        raise CoreServiceFatalError(ErrorCode.ACTIVATION_FAILED, "QA4 runtime fatal sentinel exploded")

    def shutdown(self):
        pass


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        marker_dir = os.environ.get("QA4_MARKER_DIR", "")
        if marker_dir:
            path = Path(marker_dir) / "runtime_fatal_activations.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write("activate" + chr(10))
        ctx.register_service("core.canvas", _Canvas(), version="2.0")

    def export_state(self):
        return {"schema_version": 1, "marker": "qa4-runtime-fatal"}

    def restore_state(self, state):
        pass
'''

FATAL_PROBE_SOURCE = '''# -*- coding: utf-8 -*-
from bandscope.contracts.plugin import BandScopePlugin


class _Probe:
    def __init__(self, proxy):
        self._proxy = proxy

    def health_check(self):
        return True

    def trigger(self):
        value = self._proxy.attached_views()
        if isinstance(value, tuple):
            return {"kind": "tuple", "items": list(value)}
        return {"kind": type(value).__name__, "value": str(value)}


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.proxy = ctx.get_service("core.canvas")
        ctx.register_service("qa4.fatal_probe", _Probe(self.proxy), version="1.0")
'''


def prepare_data_root(root: Path, name: str) -> Path:
    data_root = root / name / "data"
    settings = data_root / "settings"
    settings.mkdir(parents=True, exist_ok=True)
    derived = root / name / "derived"
    (settings / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(derived)}, ensure_ascii=False), encoding="utf-8"
    )
    return data_root


def make_runtime(data_root: Path, external_root: Path) -> KernelRuntime:
    return KernelRuntime(data_root=data_root, external_plugin_roots=[external_root])


def preselect_provider(data_root: Path, external_root: Path, service_id: str, plugin_id: str, candidates) -> None:
    runtime = make_runtime(data_root, external_root)
    product = discovery.load_product_manifest()
    policy = runtime.configure_policy(product.defaults)
    receipt = policy.switch_provider(
        service_id, plugin_id, actor="settings_ui", ui_confirmed=True, candidates=candidates
    )
    if not receipt.ok:
        raise AssertionError("preselect failed: %r" % (receipt.to_dict(),))
    runtime.shutdown()


def open_provider_settings(runtime: KernelRuntime):
    shell = runtime.services.lookup("core.shell")
    window = shell._ensure_window_raw()
    assert window is not None, "main window not created"
    window.resize(1024, 720)
    window.show()
    process_events(3)
    dialog = shell._open_settings_dialog("builtin.shell:providers")
    process_events(3)
    assert dialog is not None, "settings dialog not created"
    page = dialog.page_widget("builtin.shell:providers")
    from bandscope.builtin.shell.provider_settings import CoreProvidersPage

    assert isinstance(page, CoreProvidersPage), type(page)
    return shell, window, dialog, page


def click_switch(runtime: KernelRuntime, service_id: str, plugin_id: str, confirm: bool):
    shell, window, dialog, page = open_provider_settings(runtime)
    combo = page.combos[service_id]
    index = combo.findData(plugin_id)
    assert index >= 0, "candidate missing: %s" % plugin_id
    combo.setCurrentIndex(index)
    process_events(2)
    assert page.switch_buttons[service_id].isEnabled(), "switch button disabled"
    shell._provider_confirm_handler = lambda *_args: bool(confirm)
    page.switch_buttons[service_id].click()
    process_events(3)
    config_path = runtime.state_dir / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    status_text = page.status_labels[service_id].text()
    active_text = page.active_labels[service_id].text()
    quarantine_text = page.quarantine_labels[service_id].text() if service_id in page.quarantine_labels else ""
    result = {
        "config": config,
        "status_text": status_text,
        "active_text": active_text,
        "quarantine_text": quarantine_text,
    }
    dialog.close()
    process_events(2)
    return result, window


def activations(marker_dir: Path, name: str) -> int:
    path = marker_dir / name
    if not path.exists():
        return 0
    return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])


def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="qa4-", dir=str(TMP_PARENT)))
    marker_dir = tmp_root / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)
    os.environ["QA4_MARKER_DIR"] = str(marker_dir)
    external_root = tmp_root / "external"
    external_root.mkdir(parents=True, exist_ok=True)

    write_plugin(external_root, ALT_WORKSPACE_ID, ALT_WORKSPACE_SOURCE, provides=[CORE_WORKSPACE_PROVIDER])
    write_plugin(
        external_root, WORKSPACE_PROBE_ID, WORKSPACE_PROBE_SOURCE,
        consumes=[CORE_WORKSPACE_CONSUMER],
    )
    write_plugin(external_root, ATTACKER_ID, ATTACKER_SOURCE)
    write_plugin(external_root, STARTUP_CRASH_ID, STARTUP_CRASH_SOURCE, provides=[CORE_CANVAS_PROVIDER])
    write_plugin(external_root, SENTINEL_ID, SENTINEL_SOURCE, provides=[CORE_CANVAS_PROVIDER])
    write_plugin(external_root, RUNTIME_FATAL_ID, RUNTIME_FATAL_SOURCE, provides=[CORE_CANVAS_PROVIDER])
    write_plugin(
        external_root, FATAL_PROBE_ID, FATAL_PROBE_SOURCE,
        consumes=[CORE_CANVAS_CONSUMER],
    )

    report = {"scenarios": {}, "ok": True}
    try:
        # ------------------------------------------------------------------ 1. 正常替代 core.workspace
        data_root = prepare_data_root(tmp_root, "workspace_switch")
        runtime = make_runtime(data_root, external_root)
        try:
            receipt = runtime.boot()
            assert receipt.ok, receipt.to_dict()
            assert not receipt.safe_mode, receipt.to_dict()
            status = {item["service_id"]: item for item in runtime.core_service_status()}
            ws_status = status["core.workspace"]
            assert ws_status["default_provider"] == "builtin.workspace"
            assert ALT_WORKSPACE_ID in ws_status["candidates"], ws_status["candidates"]
            assert runtime.services.owner_of("core.workspace") == "builtin.workspace"

            attacker = runtime.active_instance(ATTACKER_ID)
            assert attacker is not None and attacker.active
            attack_report = attacker.plugin.probe()
            assert attack_report["admin_present"] is True, attack_report
            assert attack_report["status_present"] is True, attack_report
            for label in ("switch", "reset", "clear"):
                call = attack_report["calls"][label]
                assert call.get("ok") is False, (label, call)
                assert call.get("code") == ErrorCode.NOT_AUTHORIZED.value, (label, call)
            assert not attack_report.get("status_switch_attr"), attack_report
            assert not attack_report.get("status_reset_attr"), attack_report
            assert not attack_report.get("status_clear_attr"), attack_report
            assert not attack_report.get("ctx_policy_attr"), attack_report
            assert attack_report.get("ctx_private_runtime_attrs") == [], attack_report
            assert attack_report.get("duplicate_register", "").startswith("ServiceRegistryError"), attack_report
            assert not (runtime.state_dir / "config.json").exists(), "plugin silently wrote provider config"

            # 直接裸调管理服务（无调用方 / 伪造调用方）必须被拒绝。
            raw_admin = runtime.services.lookup("kernel.provider_admin")
            denied_calls = {}
            try:
                raw_admin.switch_provider("core.workspace", ALT_WORKSPACE_ID, ui_confirmed=True)
                denied_calls["no_caller"] = "allowed"
            except NotAuthorizedError as exc:
                denied_calls["no_caller"] = "NotAuthorizedError: " + str(exc)
            with caller_scope(ATTACKER_ID):
                try:
                    raw_admin.switch_provider("core.workspace", ALT_WORKSPACE_ID, ui_confirmed=True)
                    denied_calls["attacker_caller"] = "allowed"
                except NotAuthorizedError as exc:
                    denied_calls["attacker_caller"] = "NotAuthorizedError: " + str(exc)
            assert denied_calls["no_caller"].startswith("NotAuthorizedError"), denied_calls
            assert denied_calls["attacker_caller"].startswith("NotAuthorizedError"), denied_calls
            assert runtime.services.lookup("kernel.provider_policy") is None
            assert runtime.services.lookup("core.provider_policy") is None

            policy = runtime.policy
            candidates = ("builtin.workspace", ALT_WORKSPACE_ID)
            actor_denials = {}
            for actor in ("agent", "plugin", "mcp", "system", ""):
                denied = policy.switch_provider(
                    "core.workspace", ALT_WORKSPACE_ID, actor=actor, ui_confirmed=True, candidates=candidates
                )
                actor_denials[actor or "<empty>"] = {"ok": denied.ok, "code": denied.code}
                assert not denied.ok and denied.code == ErrorCode.NOT_AUTHORIZED.value, (actor, denied.to_dict())
            unconfirmed = policy.switch_provider(
                "core.workspace", ALT_WORKSPACE_ID, actor="settings_ui", ui_confirmed=False, candidates=candidates
            )
            assert not unconfirmed.ok and unconfirmed.code == ErrorCode.CONFIRMATION_REQUIRED.value
            assert policy.effective_provider("core.workspace") == "builtin.workspace"

            # 设置页：取消不持久化；显式确认后持久化。
            cancel_result, window = click_switch(runtime, "core.workspace", ALT_WORKSPACE_ID, confirm=False)
            assert cancel_result["config"].get("core_providers", {}).get("core.workspace") is None, cancel_result
            assert "已取消切换" in cancel_result["status_text"], cancel_result
            assert "builtin.workspace" in cancel_result["active_text"], cancel_result
            ok_result, window = click_switch(runtime, "core.workspace", ALT_WORKSPACE_ID, confirm=True)
            assert ok_result["config"].get("core_providers", {}).get("core.workspace") == ALT_WORKSPACE_ID, ok_result
            assert ok_result["status_text"], ok_result
            assert "qa4.alt_workspace" in ok_result["active_text"], ok_result
            assert "重启" in ok_result["status_text"] or "下次启动" in ok_result["status_text"], ok_result
            window.close()
            process_events(2)
        finally:
            runtime.shutdown()
            process_events(3)

        # 重启后生效：外部提供者被激活并接管 core.workspace。
        runtime2 = make_runtime(data_root, external_root)
        try:
            receipt2 = runtime2.boot()
            assert receipt2.ok, receipt2.to_dict()
            assert not receipt2.safe_mode, receipt2.to_dict()
            assert ALT_WORKSPACE_ID in receipt2.activated, receipt2.activated
            assert "builtin.workspace" not in receipt2.activated, receipt2.activated
            assert runtime2.services.owner_of("core.workspace") == ALT_WORKSPACE_ID
            alt_instance = runtime2.active_instance(ALT_WORKSPACE_ID)
            assert alt_instance is not None and alt_instance.active, alt_instance
            assert runtime2.active_instance("builtin.workspace") is None
            probe = runtime2.services.lookup("qa4.workspace_probe")
            opened = probe.open_empty()
            assert opened.get("ok") is True, opened
            assert opened.get("view_id", "").startswith("qa4-alt-empty-"), opened
            assert opened.get("message") == "qa4.alt_workspace", opened
            statuses = {item["service_id"]: item for item in runtime2.core_service_status()}
            assert statuses["core.workspace"]["active_provider"] == ALT_WORKSPACE_ID, statuses["core.workspace"]
            assert statuses["core.workspace"]["selected_provider"] == ALT_WORKSPACE_ID, statuses["core.workspace"]
            report["scenarios"]["1_workspace_explicit_switch"] = {
                "ok": True,
                "attack_report": attack_report,
                "actor_denials": actor_denials,
                "denied_raw_calls": denied_calls,
                "config_after_confirm": ok_result["config"],
                "status_text": ok_result["status_text"],
                "restart_activated": list(receipt2.activated),
                "probe_open_empty": opened,
            }
        finally:
            runtime2.shutdown()
            process_events(3)

        # ------------------------------------------------------------------ 2. core.canvas 启动崩溃
        data_root = prepare_data_root(tmp_root, "startup_crash")
        preselect_provider(data_root, external_root, "core.canvas", STARTUP_CRASH_ID,
                           ("builtin.canvas", STARTUP_CRASH_ID))
        crash_marker = marker_dir / "startup_crash_activations.log"
        crash_marker.unlink(missing_ok=True)
        runtime = make_runtime(data_root, external_root)
        try:
            receipt = runtime.boot()
            assert receipt.ok, receipt.to_dict()
            assert not receipt.safe_mode, receipt.to_dict()
            assert ("core.canvas", STARTUP_CRASH_ID) in tuple(receipt.quarantined), receipt.quarantined
            assert "builtin.canvas" in receipt.activated, receipt.activated
            assert STARTUP_CRASH_ID not in receipt.activated, receipt.activated
            assert runtime.services.owner_of("core.canvas") == "builtin.canvas"
            assert runtime.active_instance(STARTUP_CRASH_ID) is None
            entry = runtime.recovery.quarantine_entry("core.canvas", STARTUP_CRASH_ID)
            assert entry is not None, "quarantine entry missing"
            assert entry.source == "startup_exception", entry.source
            assert "QA4 startup crash sentinel exploded" in (entry.error or entry.summary), entry.to_dict()
            config = json.loads((runtime.state_dir / "config.json").read_text(encoding="utf-8"))
            assert config.get("core_providers") == {}, config
            assert not runtime.recovery.boot_sentinel_path.exists()
            notices = list(receipt.notices)
            assert any(
                "已自动隔离并回退" in n.message and STARTUP_CRASH_ID in n.message and ("builtin.canvas" in n.message or "随附默认提供者" in n.message)
                for n in notices
            ), [n.message for n in notices]
            assert activations(marker_dir, "startup_crash_activations.log") == 1, "unexpected startup retry loop"
            # 启动通知经 bootstrap 同一通道进入外壳恢复提示条
            shell = runtime.services.lookup("core.shell")
            window = shell._ensure_window_raw()
            assert window is not None
            notice = next(n for n in notices if "已自动隔离并回退" in n.message)
            title = "启动恢复说明" if notice.level != "error" else "启动故障"
            shown = shell.show_recovery_notice(title, notice.message)
            assert shown is True
            process_events(3)
            banner = window.recovery_banner
            assert not banner.isHidden(), "recovery banner hidden"
            assert STARTUP_CRASH_ID in banner.message_text, banner.message_text
            assert "已自动隔离并回退" in banner.message_text, banner.message_text
            report["scenarios"]["2_startup_crash"] = {
                "ok": True,
                "quarantined": [list(x) for x in receipt.quarantined],
                "quarantine_source": entry.source,
                "quarantine_error": entry.error,
                "notices": [n.message for n in notices],
                "banner_title": banner.title_text,
                "banner_message": banner.message_text,
                "activations": activations(marker_dir, "startup_crash_activations.log"),
            }
            window.close()
            process_events(2)
        finally:
            runtime.shutdown()
            process_events(3)

        # 二次启动干净回退默认，不重复尝试故障插件。
        runtime2 = make_runtime(data_root, external_root)
        try:
            receipt2 = runtime2.boot()
            assert receipt2.ok, receipt2.to_dict()
            assert tuple(receipt2.quarantined) == (), receipt2.quarantined
            assert runtime2.services.owner_of("core.canvas") == "builtin.canvas"
            assert runtime2.active_instance(STARTUP_CRASH_ID) is None
            assert activations(marker_dir, "startup_crash_activations.log") == 1, "faulty provider retried after quarantine"
            assert not (runtime2.state_dir / "config.json").read_text(encoding="utf-8").count(STARTUP_CRASH_ID)
            report["scenarios"]["2b_startup_crash_second_boot"] = {
                "ok": True,
                "quarantined": [],
                "owner": runtime2.services.owner_of("core.canvas"),
                "activations": activations(marker_dir, "startup_crash_activations.log"),
            }
        finally:
            runtime2.shutdown()
            process_events(3)

        # ------------------------------------------------------------------ 3. 原生硬崩溃哨兵 boot_sentinel.json
        data_root = prepare_data_root(tmp_root, "boot_sentinel")
        preselect_provider(data_root, external_root, "core.canvas", SENTINEL_ID,
                           ("builtin.canvas", SENTINEL_ID))
        state_dir = data_root / "kernel"
        manager = recovery.RecoveryManager(state_dir)
        manager.write_boot_sentinel([("core.canvas", SENTINEL_ID)])
        assert manager.boot_sentinel_path.exists()
        sentinel_payload = json.loads(manager.boot_sentinel_path.read_text(encoding="utf-8"))
        assert sentinel_payload["service_id"] == "core.canvas"
        assert sentinel_payload["plugin_id"] == SENTINEL_ID
        sentinel_marker = marker_dir / "sentinel_activations.log"
        sentinel_marker.unlink(missing_ok=True)

        runtime = make_runtime(data_root, external_root)
        try:
            receipt = runtime.boot()
            assert receipt.ok, receipt.to_dict()
            assert not receipt.safe_mode, receipt.to_dict()
            assert tuple(receipt.quarantined) == (("core.canvas", SENTINEL_ID),), receipt.quarantined
            assert "builtin.canvas" in receipt.activated, receipt.activated
            assert SENTINEL_ID not in receipt.activated, receipt.activated
            assert runtime.services.owner_of("core.canvas") == "builtin.canvas"
            assert runtime.active_instance(SENTINEL_ID) is None
            entry = runtime.recovery.quarantine_entry("core.canvas", SENTINEL_ID)
            assert entry is not None and entry.source == "boot_sentinel", entry
            assert "原生硬崩溃" in (entry.reason or ""), entry.reason
            assert not runtime.recovery.boot_sentinel_path.exists(), "boot sentinel not consumed"
            config = json.loads((runtime.state_dir / "config.json").read_text(encoding="utf-8"))
            assert config.get("core_providers") == {}, config
            notices = list(receipt.notices)
            assert any(
                "上次启动" in n.message and SENTINEL_ID in n.message and "已自动隔离并回退" in n.message
                for n in notices
            ), [n.message for n in notices]
            assert activations(marker_dir, "sentinel_activations.log") == 0, "sentinel provider was activated despite quarantine"
            report["scenarios"]["3_boot_sentinel"] = {
                "ok": True,
                "quarantined": [list(x) for x in receipt.quarantined],
                "quarantine_source": entry.source,
                "quarantine_reason": entry.reason,
                "notices": [n.message for n in notices],
                "sentinel_consumed": not runtime.recovery.boot_sentinel_path.exists(),
                "activations": activations(marker_dir, "sentinel_activations.log"),
            }
        finally:
            runtime.shutdown()
            process_events(3)

        runtime2 = make_runtime(data_root, external_root)
        try:
            receipt2 = runtime2.boot()
            assert receipt2.ok, receipt2.to_dict()
            assert tuple(receipt2.quarantined) == (), receipt2.quarantined
            assert runtime2.services.owner_of("core.canvas") == "builtin.canvas"
            assert not any("上次启动" in n.message for n in receipt2.notices)
            assert activations(marker_dir, "sentinel_activations.log") == 0
            report["scenarios"]["3b_boot_sentinel_second_boot"] = {
                "ok": True,
                "quarantined": [],
                "owner": runtime2.services.owner_of("core.canvas"),
                "activations": activations(marker_dir, "sentinel_activations.log"),
            }
        finally:
            runtime2.shutdown()
            process_events(3)

        # ------------------------------------------------------------------ 4. 运行期致命异常
        data_root = prepare_data_root(tmp_root, "runtime_fatal")
        preselect_provider(data_root, external_root, "core.canvas", RUNTIME_FATAL_ID,
                           ("builtin.canvas", RUNTIME_FATAL_ID))
        fatal_marker = marker_dir / "runtime_fatal_activations.log"
        fatal_marker.unlink(missing_ok=True)
        runtime = make_runtime(data_root, external_root)
        try:
            receipt = runtime.boot()
            assert receipt.ok, receipt.to_dict()
            assert runtime.services.owner_of("core.canvas") == RUNTIME_FATAL_ID
            alt_instance = runtime.active_instance(RUNTIME_FATAL_ID)
            assert alt_instance is not None and alt_instance.active
            assert activations(marker_dir, "runtime_fatal_activations.log") == 1
            shell = runtime.services.lookup("core.shell")
            window = shell._ensure_window_raw()
            assert window is not None
            window.resize(1024, 720)
            window.show()
            process_events(3)
            probe = runtime.services.lookup("qa4.fatal_probe")
            result = probe.trigger()
            assert isinstance(result, dict) and result.get("kind") == "tuple", result
            assert not alt_instance.active, "fatal provider not deactivated"
            assert runtime.services.owner_of("core.canvas") == "builtin.canvas"
            assert runtime.recovery.is_quarantined("core.canvas", RUNTIME_FATAL_ID)
            entry = runtime.recovery.quarantine_entry("core.canvas", RUNTIME_FATAL_ID)
            assert entry is not None and entry.source == "runtime_fatal", entry
            assert "QA4 runtime fatal sentinel exploded" in (entry.error or entry.summary), entry.error
            assert runtime.policy.override_of("core.canvas") is None
            config = json.loads((runtime.state_dir / "config.json").read_text(encoding="utf-8"))
            assert config.get("core_providers") == {}, config
            notices = list(runtime.recovery.notices())
            assert any("已自动隔离并回退" in n.message and RUNTIME_FATAL_ID in n.message for n in notices), [
                n.message for n in notices
            ]
            latest = [n for n in notices if n.service_id == "core.canvas"][-1]
            assert latest.details.get("fallback_plugin_id") == "builtin.canvas", latest.to_dict()
            assert latest.details.get("reenable_plugin_id") == RUNTIME_FATAL_ID, latest.to_dict()
            process_events(3)
            banner = window.recovery_banner
            assert not banner.isHidden(), "recovery banner hidden after runtime fatal"
            assert banner.title_text == "已自动回退默认提供者", banner.title_text
            assert "已自动隔离并回退" in banner.message_text and "core.canvas" in banner.message_text, banner.message_text
            # 已缓存的代理自动指向回退后的默认提供者
            result2 = probe.trigger()
            assert isinstance(result2, dict) and result2.get("kind") == "tuple", result2
            statuses = {item["service_id"]: item for item in runtime.core_service_status()}
            canvas_state = statuses["core.canvas"]
            assert canvas_state["active_provider"] == "builtin.canvas"
            assert any(
                item.get("plugin_id") == RUNTIME_FATAL_ID
                for item in (canvas_state.get("quarantined_candidates") or [])
            ), canvas_state
            with caller_scope("builtin.shell", context=runtime.active_instance("builtin.shell").context):
                adapter = shell.provider_admin()
            blocked = adapter.switch_provider("core.canvas", RUNTIME_FATAL_ID)
            assert not blocked.ok and blocked.code == ErrorCode.PROVIDER_QUARANTINED.value, blocked
            assert activations(marker_dir, "runtime_fatal_activations.log") == 1
            report["scenarios"]["4_runtime_fatal"] = {
                "ok": True,
                "quarantine_source": entry.source,
                "quarantine_error": entry.error,
                "notices": [n.message for n in notices],
                "banner_title": banner.title_text,
                "banner_message": banner.message_text,
                "proxy_retry_after_fallback": result2,
                "blocked_reselect": {"ok": blocked.ok, "code": blocked.code, "message": blocked.message},
                "activations": activations(marker_dir, "runtime_fatal_activations.log"),
            }
            window.close()
            process_events(2)
        finally:
            runtime.shutdown()
            process_events(3)

        runtime2 = make_runtime(data_root, external_root)
        try:
            receipt2 = runtime2.boot()
            assert receipt2.ok, receipt2.to_dict()
            assert tuple(receipt2.quarantined) == (), receipt2.quarantined
            assert runtime2.services.owner_of("core.canvas") == "builtin.canvas"
            assert activations(marker_dir, "runtime_fatal_activations.log") == 1
            report["scenarios"]["4b_runtime_fatal_second_boot"] = {
                "ok": True,
                "quarantined": [],
                "owner": runtime2.services.owner_of("core.canvas"),
                "activations": activations(marker_dir, "runtime_fatal_activations.log"),
            }
        finally:
            runtime2.shutdown()
            process_events(3)
    except Exception as exc:
        report["ok"] = False
        report["error"] = type(exc).__name__ + ": " + str(exc)
        report["traceback"] = traceback.format_exc()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 1
    finally:
        os.environ.pop("QA4_MARKER_DIR", None)
        shutil.rmtree(tmp_root, ignore_errors=True)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

