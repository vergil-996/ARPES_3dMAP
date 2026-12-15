# -*- coding: utf-8 -*-
"""Shared helpers for scripts/validation/verify_agent_dual_mode.py.

No network, no real model. The scripted transport below replaces
bandscope.agent.deepseek.stream by being passed to TaskController(transport=...).
Qt and bandscope imports are deferred until after the caller isolated the runtime.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path


# --------------------------------------------------------------------------- report
class Report:
    def __init__(self, output_dir, *, data_path):
        self.output_dir = Path(output_dir)
        self.data_path = str(data_path)
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        self.scenarios = {}
        self.checks = []
        self.defects = []
        self.screenshots = []
        self.limitations = []
        self.environment = {}

    def scenario(self, name, title):
        entry = self.scenarios.get(name)
        if entry is None:
            entry = {"name": name, "title": title, "checks": []}
            self.scenarios[name] = entry
        return entry

    def check(self, scenario, name, passed, evidence="", *, executed=True, reason=""):
        entry = {
            "scenario": scenario,
            "name": name,
            "executed": bool(executed),
            "passed": (bool(passed) if executed else None),
            "evidence": str(evidence or ""),
            "reason": str(reason or ""),
        }
        self.checks.append(entry)
        sc = self.scenario(scenario, scenario)
        sc["checks"].append(entry)
        mark = "PASS" if (executed and passed) else ("SKIP" if not executed else "FAIL")
        print(f"[{mark}] {scenario} :: {name}" + (f" -- {evidence}" if evidence else "")
              + (f" -- {reason}" if reason and not executed else ""), flush=True)
        return entry

    def skip(self, scenario, name, reason):
        return self.check(scenario, name, None, "", executed=False, reason=reason)

    def defect(self, scenario, title, reproduction, evidence=""):
        item = {"scenario": scenario, "title": title, "reproduction": reproduction,
                "evidence": str(evidence or "")}
        self.defects.append(item)
        print(f"[DEFECT] {scenario} :: {title}", flush=True)
        return item

    def screenshot(self, scenario, name, widget, *, subdir="screenshots"):
        path = self.output_dir / subdir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        ok = bool(widget.grab().save(str(path)))
        if ok:
            rel = str(path.relative_to(self.output_dir)).replace("\\", "/")
            self.screenshots.append({"scenario": scenario, "file": rel, "name": name})
        return path if ok else None

    def limitation(self, text):
        self.limitations.append(str(text))

    def summarize(self):
        summary = {}
        for name, sc in self.scenarios.items():
            checks = sc["checks"]
            executed = [c for c in checks if c["executed"]]
            not_executed = [c for c in checks if not c["executed"]]
            passed = all(c["passed"] for c in executed) if executed else False
            summary[name] = {
                "title": sc["title"],
                "status": ("passed" if executed and passed else
                           "failed" if executed else "not_executed"),
                "executed": bool(executed),
                "passed": bool(executed and passed),
                "executed_checks": len(executed),
                "not_executed_checks": len(not_executed),
                "failed_checks": [c["name"] for c in executed if not c["passed"]],
                "not_executed": [{"name": c["name"], "reason": c["reason"]} for c in not_executed],
            }
        return summary

    def write(self, *, extra=None):
        self.output_dir.mkdir(parents=True, exist_ok=True)
        summary = self.summarize()
        payload = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "started_at": self.started,
            "data": self.data_path,
            "environment": self.environment,
            "human_visual_review": False,
            "human_visual_review_note": (
                "Automated operation, numeric assertions and screenshots are not human visual review."),
            "summary": summary,
            "scenarios": self.scenarios,
            "checks": self.checks,
            "defects": self.defects,
            "screenshots": self.screenshots,
            "limitations": self.limitations,
        }
        if extra:
            payload.update(extra)
        path = self.output_dir / "report.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path, summary


# --------------------------------------------------------------------------- scripted model
def answer(text, **usage):
    return {"choices": [{"message": {"content": text}}],
            "usage": dict({"total_tokens": 10, "prompt_tokens": 8, "completion_tokens": 2}, **usage)}


def tool_reply(name, args, cid="c1", more=None):
    calls = [{"id": cid, "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]
    for index, (other_name, other_args) in enumerate(more or (), 2):
        calls.append({"id": f"c{index}",
                      "function": {"name": other_name,
                                   "arguments": json.dumps(other_args, ensure_ascii=False)}})
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}],
            "usage": {"total_tokens": 10}}


def batch_reply(*calls):
    tool_calls = []
    for index, item in enumerate(calls, 1):
        if len(item) == 2:
            name, args = item
            cid = f"c{index}"
        else:
            name, args, cid = item
        tool_calls.append({"id": cid,
                           "function": {"name": name,
                                        "arguments": json.dumps(args, ensure_ascii=False)}})
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": tool_calls}}],
            "usage": {"total_tokens": 10}}


class ScriptedTransport:
    """Offline model double matching deepseek.stream(settings, payload, timeout, on_delta)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.bodies = []
        self.calls = 0
        self.lock = threading.Lock()
        self.gate = None
        self.entered = threading.Event()

    def push(self, *replies):
        with self.lock:
            self.replies.extend(replies)

    def clear(self):
        with self.lock:
            self.replies.clear()

    def __call__(self, settings, body, timeout, on_delta):
        self.entered.set()
        gate = self.gate
        if gate is not None:
            gate.wait(timeout=20)
        with self.lock:
            self.bodies.append(json.loads(json.dumps(body, ensure_ascii=False, default=str)))
            self.calls += 1
            if not self.replies:
                raise RuntimeError("scripted transport has no reply queued")
            item = self.replies.pop(0)
        if callable(item):
            item = item(body)
        return item

    def tool_names(self, index=-1):
        if not self.bodies:
            return set()
        body = self.bodies[index]
        return {tool.get("function", {}).get("name") for tool in body.get("tools", [])}


# --------------------------------------------------------------------------- UI pumping
def pump(app, dialog=None, *, seconds=0.05, until=None, timeout=20.0):
    started = time.monotonic()
    while True:
        app.processEvents()
        if dialog is not None:
            try:
                dialog._tick()
            except RuntimeError:
                pass
        if until is not None:
            if until():
                return True
        elif time.monotonic() - started >= seconds:
            return True
        if time.monotonic() - started > timeout:
            return False if until is not None else True
        time.sleep(0.008)


def wait_until(app, dialog, condition, timeout=20.0):
    return bool(pump(app, dialog, until=condition, timeout=timeout))


def card_events(controller):
    cards = []
    listener = controller.listener
    if callable(listener):
        return cards
    return cards


def latest_card_from_dialog(dialog, kind=None, status=None):
    result = None
    for value in dialog._cards.values():
        if not isinstance(value, dict):
            continue
        if kind is not None and value.get("kind") != kind:
            continue
        if status is not None and value.get("status") != status:
            continue
        result = value
    return result


def card_widget(dialog, card_id):
    return dialog._card_widgets.get(str(card_id))


def current_entries(controller):
    session = getattr(controller, "session", None)
    return list(getattr(session, "entries", []) or [])


def entries_of(controller, kind=None, name=None):
    result = []
    for entry in current_entries(controller):
        if not isinstance(entry, dict):
            continue
        if kind is not None and entry.get("kind") != kind:
            continue
        if name is not None and entry.get("name") != name:
            continue
        result.append(entry)
    return result


def notices(controller):
    return [entry for entry in current_entries(controller)
            if isinstance(entry, dict) and entry.get("kind") == "notice"]


def notice_codes(controller):
    return [str(entry.get("code") or "") for entry in notices(controller)]


def _live_children(widget, klass):
    from PyQt5 import sip
    result = []
    try:
        children = widget.findChildren(klass)
    except RuntimeError:
        return result
    for child in children:
        try:
            if sip.isdeleted(child) or child.isHidden():
                continue
            result.append(child)
        except RuntimeError:
            continue
    return result


def text_of_labels(widget):
    from PyQt5.QtWidgets import QLabel
    return [label.text() for label in _live_children(widget, QLabel)]


def button_texts(widget):
    from PyQt5.QtWidgets import QPushButton
    return [button.text() for button in _live_children(widget, QPushButton)]


def flush_deferred_deletes(app):
    from PyQt5.QtCore import QCoreApplication, QEvent
    try:
        app.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
    except Exception:
        pass


def scroll_to_card(dialog, widget, app):
    if widget is None:
        return
    try:
        dialog.scroll.ensureWidgetVisible(widget)
    except Exception:
        pass
    app.processEvents()


def make_agent(window, config, transport, *, app, skill_store=None):
    """Create the real TaskController + real AgentDialog bound to one real window."""
    from PyQt5.QtWidgets import QDialog
    from bandscope.app.agent_task_controller import TaskController
    from bandscope.ui.agent_dialog import AgentDialog

    holder = {}

    def listener(event):
        dialog = holder.get("dialog")
        if dialog is not None:
            try:
                dialog._on_event(event)
            except RuntimeError:
                pass

    controller = TaskController(window, config, listener=listener, transport=transport)
    dialog = AgentDialog(window, controller=controller,
                         skill_store=skill_store or getattr(config, "skill_store", None))
    holder["dialog"] = dialog
    window.agent_dialog = dialog

    def _pair(client):
        return controller.pair_mcp(client)

    try:
        dialog.bridge._pair_provider = _pair
    except Exception:
        pass
    dialog.refresh_sources()
    dialog.showNormal()
    dialog.raise_()
    dialog.activateWindow()
    app.processEvents()
    # Replay the session the dialog selected during construction now that the listener is wired.
    try:
        if dialog.current is not None:
            dialog._activate_session(dialog.current)
        else:
            controller.select_session(None)
    except Exception:
        pass
    dialog._read_snapshot()
    pump(app, dialog, seconds=0.15)
    return dialog, controller


def close_agent(dialog, app, *, pump_seconds=0.08):
    try:
        dialog.reject()
    except RuntimeError:
        pass
    pump(app, None, seconds=pump_seconds)


def new_session(dialog, controller, app):
    # stop or pause a running task, then click the real "新建会话" button
    snap = controller.snapshot()
    if snap.get("running") or snap.get("state") not in ("idle", "done", "stopped", "paused"):
        if snap.get("state") == "paused":
            controller.resume()
            pump(app, dialog, seconds=0.05)
        controller.stop()
        pump(app, dialog, until=lambda: not controller.snapshot().get("running"), timeout=5)
    dialog.fresh.setEnabled(True)
    dialog.fresh.click()
    app.processEvents()
    pump(app, dialog, seconds=0.08)
    return controller.snapshot()


def send_text(dialog, controller, text, app, *, timeout=20.0, until=None):
    dialog.prompt.setPlainText(text)
    app.processEvents()
    ok = dialog.start()
    if not ok:
        raise AssertionError("dialog.start() refused: " + repr(controller.snapshot()))
    if until is not None:
        if not wait_until(app, dialog, until, timeout=timeout):
            raise TimeoutError("wait after send timed out; state=" + repr(controller.snapshot().get("state")))
    return ok


def set_policy_ui(dialog, controller, level, app):
    index = dialog.mode.findData(level)
    assert index >= 0
    dialog.mode.setCurrentIndex(index)
    app.processEvents()
    pump(app, dialog, seconds=0.05)
    return controller.snapshot().get("policy")


def set_work_mode_ui(dialog, controller, mode, app):
    assert dialog._choose_work_mode(mode)
    pump(app, dialog, seconds=0.05)
    return controller.snapshot().get("work_mode")


def toggle_source_ui(dialog, controller, source_id, on, app):
    dialog._toggle_source(source_id, on)
    pump(app, dialog, seconds=0.05)
    return controller.snapshot()


def set_builtin_ui(dialog, controller, name, app):
    assert dialog._choose_builtin(name)
    pump(app, dialog, seconds=0.05)


def wait_state(app, dialog, controller, states, timeout=20.0):
    if isinstance(states, str):
        states = (states,)
    ok = wait_until(app, dialog, lambda: controller.snapshot().get("state") in states, timeout=timeout)
    if not ok:
        raise TimeoutError("state %r not reached; snapshot=%r" % (states, controller.snapshot()))
    return controller.snapshot()


def wait_card(app, dialog, controller, kind, status="open", timeout=20.0):
    def check():
        return latest_card_from_dialog(dialog, kind, status) is not None
    if not wait_until(app, dialog, check, timeout=timeout):
        raise TimeoutError("card %s/%s not found; cards=%r" % (kind, status, list(dialog._cards.values())))
    card = latest_card_from_dialog(dialog, kind, status)
    widget = card_widget(dialog, card.get("id"))
    scroll_to_card(dialog, widget, app)
    app.processEvents()
    return card, widget


# --------------------------------------------------------------------------- modal dialogs
def schedule_modal_click(app, button_text, *, screenshot_widget=None, timeout_ms=8000):
    """Schedule a click on a button of the next modal QMessageBox (runs nested event loop)."""
    from PyQt5.QtCore import QTimer, Qt
    from PyQt5.QtWidgets import QAbstractButton

    wanted = [button_text] if isinstance(button_text, str) else list(button_text)
    deadline = time.monotonic() + timeout_ms / 1000.0
    result = {"clicked": False, "seen": []}

    def attempt():
        if time.monotonic() > deadline:
            return
        widget = app.activeModalWidget()
        if widget is None:
            QTimer.singleShot(40, attempt)
            return
        texts = [button.text().replace("&", "") for button in widget.findChildren(QAbstractButton)]
        for text in texts:
            if text not in result["seen"]:
                result["seen"].append(text)
        target = None
        for button in widget.findChildren(QAbstractButton):
            label = button.text().replace("&", "")
            if label in wanted or any(item and item in label for item in wanted):
                target = button
                break
        if target is None:
            QTimer.singleShot(40, attempt)
            return
        result["clicked"] = True
        if screenshot_widget is not None:
            try:
                screenshot_widget(widget)
            except Exception:
                pass
        target.click()

    QTimer.singleShot(80, attempt)
    return result


# --------------------------------------------------------------------------- synthetic plugin sources
def plugin_manifest(plugin_id, *, name, version="1.0.0", description="",
                    app_version=None, entry_point="entry:EnergyWindowPlugin"):
    from bandscope.app_metadata import APP_VERSION
    return {
        "id": plugin_id,
        "name": name,
        "version": version,
        "api_version": 6,
        "requires_app": app_version or APP_VERSION,
        "entry_point": entry_point,
        "capabilities": ["opacity_multiplier"],
        "description": description,
        "author": "BandScope local acceptance",
    }


def plugin_entry(*, initial=30, tag="v1", fail=False, timer=True):
    failure = '        raise RuntimeError("constructor boom")\n' if fail else ""
    return (
        "# -*- coding: utf-8 -*-\n"
        "from PyQt5.QtCore import QTimer, Qt\n"
        "from PyQt5.QtWidgets import QLabel, QSlider, QVBoxLayout, QWidget\n"
        "\n"
        "from bandscope.extensions.api import Plugin as Base\n"
        "\n"
        f"INITIAL = {int(initial)}\n"
        f"TAG = {tag!r}\n"
        f"FAIL = {bool(fail)!r}\n"
        "\n"
        "\n"
        "class EnergyWindowPlugin(Base):\n"
        "    def __init__(self, manifest=None):\n"
        "        try:\n"
        "            super().__init__(manifest)\n"
        "        except TypeError:\n"
        "            super().__init__()\n"
        "        self.released = False\n"
        "        self.ticks = 0\n"
        "        self.timer = None\n"
        "\n"
        "    def create_panel(self, host):\n"
        f"{failure}"
        "        panel = QWidget()\n"
        "        panel.setObjectName('energyWindowPanel')\n"
        "        layout = QVBoxLayout(panel)\n"
        "        self.label = QLabel(f'能窗宽度：{INITIAL}（{TAG}）')\n"
        "        self.label.setObjectName('energyWindowLabel')\n"
        "        self.slider = QSlider(Qt.Horizontal)\n"
        "        self.slider.setObjectName('energyWindowSlider')\n"
        "        self.slider.setRange(0, 100)\n"
        "        self.slider.setValue(INITIAL)\n"
        "        self.slider.valueChanged.connect(\n"
        "            lambda value: self.label.setText(f'能窗宽度：{value}（{TAG}）'))\n"
        "        layout.addWidget(self.slider)\n"
        "        layout.addWidget(self.label)\n"
        "        self.panel = panel\n"
        + (
            "        self.timer = QTimer(panel)\n"
            "        self.timer.setInterval(50)\n"
            "        self.timer.timeout.connect(self._tick)\n"
            "        self.timer.start()\n"
            if timer else ""
        )
        + "        return panel\n"
        "\n"
        "    def _tick(self):\n"
        "        self.ticks += 1\n"
        "\n"
        "    def release(self):\n"
        "        self.released = True\n"
        "        if self.timer is not None:\n"
        "            self.timer.stop()\n"
    )


def selftest_files(*, low=40, high=80, expected=1234.0):
    files = {
        "tests/selftest.py": (
            "import numpy as np\n"
            "\n"
            "def run(inputs, params):\n"
            "    values = np.asarray(inputs['x'], dtype=np.float64)\n"
            "    low, high = float(params['low']), float(params['high'])\n"
            "    mask = (values >= low) & (values <= high)\n"
            "    return {'x': values.copy(), 'y': np.asarray([values[mask].sum()], dtype=np.float64)}\n"
        ),
        "tests/selftest.json": json.dumps({
            "schema": 1,
            "entry": "tests/selftest.py",
            "function": "run",
            "timeout": 10,
            "tests": [{
                "name": "sum_window",
                "inputs": {"x": [0.0, 50.0, 60.0, 90.0]},
                "params": {"low": low, "high": high},
                "expected": {"x": [0.0, 50.0, 60.0, 90.0], "y": [110.0]},
            }],
        }, ensure_ascii=False),
    }
    return files


def external_plugin_files(plugin_id, *, name, version="1.0.0", description=""):
    return {
        "plugin.json": json.dumps(plugin_manifest(plugin_id, name=name, version=version,
                                                  description=description), ensure_ascii=False, indent=2),
        "entry.py": plugin_entry(initial=55, tag="imported"),
        "README.md": "# " + name + "\n",
    }


def write_tree_files(directory, files):
    directory = Path(directory)
    for relative, content in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, (bytes, bytearray)):
            target.write_bytes(bytes(content))
        else:
            target.write_text(str(content), encoding="utf-8")
    return directory


def snapshot_tree(directory):
    directory = Path(directory)
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_file():
            rel = str(path.relative_to(directory)).replace("\\", "/")
            result[rel] = path.read_bytes()
    return result
