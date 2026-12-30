"""Controlled trial from a blank chat, followed by real on-screen permission choices."""
from __future__ import annotations

import argparse
import contextlib
import json
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

from .author import host, respond, turn
from .author_versions import OWNER, PID, Replay, prepare


@contextlib.contextmanager
def visible_modal(app, *, adapt):
    """Keep the real QMessageBox and buttons, avoiding a second event loop on Qt offscreen."""
    if not adapt or app.platformName() != "offscreen":
        yield
        return
    from PyQt5.QtWidgets import QMessageBox

    def pump(box):
        print("Adapted offscreen modal, showing Qt message box", flush=True)
        box.setModal(True)
        box.show()
        until = time.monotonic() + 20
        while box.isVisible() and time.monotonic() < until:
            app.processEvents()
            time.sleep(.02)
        if box.isVisible():
            box.close()
            raise TimeoutError("No user response to visible scope dialog")
        return box.result()

    with patch.object(QMessageBox, "exec_", pump):
        yield


def exercise(h, out, *, adapt=False):
    from PyQt5.QtCore import QEvent, QTimer, Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QMessageBox

    def respond_owner(env, card, deny):
        if card.get("tool") in ("test_project", "load_project") and card["args"]["project_id"] == PID:
            return "approve", card["card_id"]
        return respond(env, card, deny)

    def flush():
        for _ in range(3):
            h.app.processEvents()
            h.app.sendPostedEvents(None, QEvent.DeferredDelete)
            time.sleep(.02)

    prepare(h)
    ctrl = h.dlg.controller
    ctrl.transport = Replay()
    row = dict(platform=h.app.platformName(), adapted_offscreen=adapt and h.app.platformName() == "offscreen",
               owner={}, choices=[])
    turn(h, row["owner"], OWNER, handler=respond_owner)
    assert h.kernel.active_instance(PID).is_trial
    key = PID + ":count"
    access = h.agent.ctx.get_service("kernel.action_access")
    flush()
    print("Platform", row["platform"], "panel", h.dlg.isVisible(), flush=True)
    for decision in ("cancel", "stale", "confirm"):
        current = next(c for c in reversed(tuple(ctrl.cards.values())) if c.get("project_id") == PID
                       and c.get("kind") == "plugin")
        cid = current["card_id"]
        ctrl.refresh_plugin_card(cid)
        flush()
        assert not h.dlg._plugin_actions_locked()
        record = dict(action=decision, digest=h.projects.store.digest(PID))
        row["choices"].append(record)

        def respond_prompt():
            box = h.app.activeModalWidget()
            if not (isinstance(box, QMessageBox) and box.windowTitle() == "调整功能使用范围"):
                return
            timer.stop()
            record["visible"] = box.isVisible()
            record["message"] = box.text()
            record["default_no"] = box.defaultButton() is box.button(QMessageBox.No)
            box.grab().save(str(out / f"{decision}.png"))
            if decision == "stale":
                with (h.projects.project_dir(PID) / "README.md").open("ab") as stream:
                    stream.write(b"\nexternal change\n")
            pressed = QMessageBox.No if decision == "cancel" else QMessageBox.Yes
            button = box.button(pressed)
            print("Click", decision, button.text(), flush=True)
            QTest.mouseClick(button, Qt.LeftButton)

        timer = QTimer(h.dlg)
        timer.timeout.connect(respond_prompt)
        timer.start(120)
        print("Opening", decision, flush=True)
        with visible_modal(h.app, adapt=adapt):
            result = h.dlg._dispatch("plugin_scope", cid, key, "internal")
        timer.stop()
        timer.deleteLater()
        flush()
        record["response"] = result
        state = h.projects.card_summary(PID, access=access)["action_scopes"][key]
        record["actual"] = state
        (out / "summary.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf8")
        assert record["visible"] and record["default_no"]
        assert state["scope"] == "manual"
        if decision == "confirm":
            assert result["ok"] and state["selected"] == "internal" and state["pending"]
        else:
            assert result.get("error_code") in ("declined", "stale_instance", "project_changed")
            assert state["selected"] == "manual"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--adapt-offscreen", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as folder, host(Path(folder), live=False, show_window=True) as h:
        exercise(h, args.out, adapt=args.adapt_offscreen)


if __name__ == "__main__":
    main()
