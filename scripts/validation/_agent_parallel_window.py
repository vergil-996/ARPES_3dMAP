# -*- coding: utf-8 -*-
"""Real-window acceptance for parallel Agent sessions (docs/plans/agent-parallel-sessions.md, stage 7).

Used only by scripts/validation/verify_agent_dual_mode.py. It drives the real
My3DAnalyzer window, the real AgentDialog with its real AgentSessionHost and real
TaskController instances, while every session receives a scripted offline
transport through AgentSessionHost.transport_factory. No network request and no
real model call.

Automated operation, assertions and screenshots are NOT human visual review.
"""
from __future__ import annotations

import gc
import hashlib
import json
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace

from scripts.validation._agent_dual_mode_support import (
    ScriptedTransport, answer, tool_reply, pump, wait_until, close_agent, send_text,
    set_policy_ui, set_work_mode_ui, toggle_source_ui, wait_card, latest_card_from_dialog,
    card_widget, entries_of, notices, current_entries, plugin_manifest, plugin_entry,
    selftest_files, text_of_labels,
)


def _json_safe(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str, sort_keys=True))


class _ModalWatcher(object):
    """Counts modal dialogs that become active while the scenario runs.

    The timer also runs inside a nested modal event loop, records the dialog and
    dismisses it so a defect cannot hang the acceptance script.
    """

    def __init__(self, app):
        from PyQt5.QtCore import QTimer
        self.app = app
        self.events = []
        self._seen = set()
        self._timer = QTimer()
        self._timer.setInterval(20)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    def _poll(self):
        try:
            widget = self.app.activeModalWidget()
        except Exception:
            return
        if widget is None:
            return
        key = id(widget)
        if key in self._seen:
            return
        self._seen.add(key)
        info = {"class": type(widget).__name__, "title": "", "text": "", "buttons": []}
        try:
            info["title"] = str(widget.windowTitle() or "")
        except Exception:
            pass
        try:
            getter = getattr(widget, "text", None)
            info["text"] = str(getter() if callable(getter) else "")[:300]
        except Exception:
            pass
        try:
            from PyQt5.QtWidgets import QAbstractButton
            info["buttons"] = [b.text().replace("&", "")
                               for b in widget.findChildren(QAbstractButton)]
        except Exception:
            pass
        self.events.append(info)
        try:
            if hasattr(widget, "reject"):
                widget.reject()
            else:
                widget.close()
        except Exception:
            pass

    def count(self):
        return len(self.events)

    def stop(self):
        try:
            self._timer.stop()
        except Exception:
            pass


def install_parallel_dialog(ctx):
    """Create a fresh real AgentDialog that uses the real AgentSessionHost path."""
    from bandscope.ui.agent_dialog import AgentDialog
    app = ctx.app
    # Retire earlier AgentDialogs owned by the window without closing their legacy
    # controllers: closing those would shut down the shared ProjectHost / trial manager.
    # Stop their timers and disconnect config.changed so they cannot fire during checks.
    def _retire(old):
        for action in (
            lambda: old.timer.stop(),
            lambda: old.config.changed.disconnect(old._config_changed),
            lambda: old.pet.set_wanted(False),
            lambda: old.pet._poll.stop(),
            lambda: old.hide(),
        ):
            try:
                action()
            except Exception:
                pass

    try:
        stale = list(ctx.window.findChildren(AgentDialog))
    except Exception:
        stale = []
    seen_old = set()
    for old in stale:
        if id(old) in seen_old:
            continue
        seen_old.add(id(old))
        _retire(old)
    current_old = getattr(ctx, "dialog", None)
    if current_old is not None and id(current_old) not in seen_old:
        _retire(current_old)
    dialog = AgentDialog(ctx.window, skill_store=ctx.skills)
    ctx.window.agent_dialog = dialog
    host = getattr(dialog, "session_host", None)
    if host is None:
        raise RuntimeError("AgentDialog did not create an AgentSessionHost")
    transports = {}

    def factory(session_id):
        sid = str(session_id or "")
        tr = ScriptedTransport()
        transports[sid] = tr
        return tr

    host.transport_factory = factory
    dialog.resize(1040, 740)
    dialog.showNormal()
    dialog.raise_()
    dialog.activateWindow()
    app.processEvents()
    pump(app, dialog, seconds=0.15)
    # Always start from a clean unsaved blank session so saved sessions from earlier
    # scenarios are neither selected as A nor modified by this acceptance.
    previous_sid = str(getattr(dialog.current, "id", "") or "")
    try:
        dialog._activate_session(dialog._blank())
        pump(app, dialog, seconds=0.15)
    except Exception:
        pass
    current_sid = str(getattr(dialog.current, "id", "") or "")
    current_tr = transports.get(current_sid)
    if current_tr is None:
        current_tr = ScriptedTransport()
        transports[current_sid] = current_tr
    if getattr(dialog, "controller", None) is not None and dialog.controller.transport is not current_tr:
        dialog.controller.transport = current_tr
    # Close the controller bound to the previously selected stored session and any
    # unbound controller left by AgentDialog.showEvent; their rows stay in the store
    # and are recreated lazily when selected later.
    try:
        if previous_sid and previous_sid != current_sid:
            host.close_session(previous_sid)
            transports.pop(previous_sid, None)
        row_ids = {str(dialog.sessions.item(i).data(Qt.UserRole))
                   for i in range(dialog.sessions.count())}
        for sid, ctrl in list(host._controllers.items()):
            if sid not in row_ids and sid != current_sid:
                host.close_session(sid)
                transports.pop(sid, None)
    except Exception:
        pass
    try:
        dialog._read_snapshot()
    except Exception:
        pass
    ctx.dialog = dialog
    ctx.controller = dialog.controller
    ctx.transport = current_tr
    ctx.parallel_transports = transports
    ctx.parallel_session_host = host
    return dialog, transports, host


def _feed_text(dialog):
    from PyQt5.QtWidgets import QLabel, QTextBrowser
    parts = []
    try:
        parts.extend(label.text() for label in dialog.feed.findChildren(QLabel))
        parts.extend(browser.toPlainText() for browser in dialog.feed.findChildren(QTextBrowser))
    except RuntimeError:
        pass
    return "\n".join(parts)


def _visible_result_buttons(dialog):
    from PyQt5.QtWidgets import QPushButton
    result = []
    try:
        for button in dialog.feed.findChildren(QPushButton):
            if button.objectName() == "resultButton" and button.isVisible():
                result.append(button)
    except RuntimeError:
        pass
    return result


def _selection_snapshot(window, page_id):
    try:
        boxes = window.selection_controller.page_selections
        entries = [{"id": str(e.selection_id), "name": str(e.name), "selection": repr(e.selection)}
                   for e in boxes.entries_for_page(page_id)]
        return {"active": boxes.active_id(page_id), "entries": entries}
    except Exception as exc:
        return {"error": repr(exc)}


def _image_digest(widget):
    try:
        from PyQt5.QtGui import QImage
        image = widget.grab().toImage().convertToFormat(QImage.Format_RGBA8888)
        ptr = image.constBits()
        ptr.setsize(image.byteCount())
        return hashlib.sha256(bytes(ptr)).hexdigest()
    except Exception:
        return ""


def _manual_color_summary(render):
    if not isinstance(render, dict):
        return {}
    style = render.get("display_style")
    levels = style.get("levels") if isinstance(style, dict) else None
    cmap_range = style.get("colormap_range") if isinstance(style, dict) else None
    return {
        "colormap": render.get("combo_cmap"),
        "s_low": (render.get("s_low") or {}).get("value") if isinstance(render.get("s_low"), dict) else None,
        "s_gamma": (render.get("s_gamma") or {}).get("value") if isinstance(render.get("s_gamma"), dict) else None,
        "s_up": (render.get("s_up") or {}).get("value") if isinstance(render.get("s_up"), dict) else None,
        "s_cmap_low": (render.get("s_cmap_low") or {}).get("value") if isinstance(render.get("s_cmap_low"), dict) else None,
        "s_cmap_high": (render.get("s_cmap_high") or {}).get("value") if isinstance(render.get("s_cmap_high"), dict) else None,
        "levels": levels,
        "colormap_range": cmap_range,
    }


def _view_snapshot(window, source_id, page_id):
    from bandscope.app.agent_operations import display_digest
    ws = window.left_workspace
    pr = getattr(window, "page_render", None)
    render = None
    try:
        if pr is not None and callable(getattr(pr, "export_state", None)):
            render = _json_safe(pr.export_state())
    except Exception as exc:
        render = {"error": repr(exc)}
    try:
        digest = display_digest(window, source_id, page_id)
    except Exception as exc:
        digest = "error:" + repr(exc)
    views = list(getattr(ws, "view_order", ()) or ())
    view_pages = []
    for vid in views:
        record = getattr(ws, "views", {}).get(vid) if isinstance(getattr(ws, "views", None), dict) else None
        view_pages.append(str(getattr(record, "page_id", "") or ""))
    try:
        zoomed = bool(window._view_is_zoomed())
    except Exception:
        zoomed = None
    try:
        context_id = id(window.current_render_context) if window.current_render_context is not None else 0
    except Exception:
        context_id = 0
    return {
        "source": str(getattr(window.source_manager, "active_id", "") or ""),
        "page": str(getattr(ws, "current_page_id", "") or ""),
        "views": tuple(str(v) for v in views),
        "view_pages": tuple(view_pages),
        "active_view": str(getattr(ws, "active_view_id", "") or ""),
        "zoomed": zoomed,
        "page_keys": tuple(sorted(str(k) for k in getattr(ws, "page_specs", {}).keys())),
        "selection": _json_safe(_selection_snapshot(window, page_id)),
        "render": render,
        "manual": _manual_color_summary(render),
        "digest": str(digest),
        "render_ready": bool(getattr(window, "_render_exact_ready", False)),
        "render_context_id": context_id,
        "image": _image_digest(pr) if pr is not None else "",
    }


def _view_diff(before, after):
    keys = ("source", "page", "views", "view_pages", "active_view", "zoomed", "page_keys",
            "selection", "render", "digest", "render_ready", "image")
    return {key: {"before": before.get(key), "after": after.get(key)}
            for key in keys if before.get(key) != after.get(key)}


def run_parallel_scenario(ctx, question_args):
    # Earlier scenarios in the same process leave unreachable Qt/Python cycles; an
    # automatic generation-2 collection during the parallel checks could run stale
    # finalizers in the middle of a JSON/session refresh. Collect them up front while
    # the previous window state is still intact.
    gc.collect()
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QAbstractButton, QPushButton
    from bandscope.core.crop_model import CropSelection
    from bandscope.ui import agent_pet as agent_pet_module
    from bandscope.ui.agent_dialog import (
        _SESSION_STATUS_ROLE, _SESSION_STATUS_RUNNING, _SESSION_STATUS_WAITING,
        _SESSION_STATUS_DONE, _SESSION_STATUS_PAUSED,
    )

    report = ctx.report
    app = ctx.app
    window = ctx.window
    S1 = "Parallel.1-Overlap"
    S2 = "Parallel.2-Outcomes"
    S3 = "Parallel.3-StatusEntry"
    S4 = "Parallel.4-DraftsIdentity"
    S5 = "Parallel.5-SwitchHide"
    S6 = "Parallel.6-CompatRecovery"
    S7 = "Parallel.Review"
    report.scenario(S1, "Two tasks advance together: A slow plugin self-test overlaps B processing the other data source (ordered timeline)")
    report.scenario(S2, "B keeps manual colour/selection/view while A finishes, waits for confirmation, is stopped and fails; A content stays in A")
    report.scenario(S3, "Session list status badges, background completion mark, result entry only switches main view on click, pet pending summary, zero modals")
    report.scenario(S4, "Per-session input drafts, session identifiers and card ownership; old cards are inert")
    report.scenario(S5, "Rapid switching and minimise-to-pet/restore do not interrupt a running task")
    report.scenario(S6, "Reopen old sessions: no auto-run, old approval, old plugin instance and late results do not resume execution")
    report.scenario(S7, "Automated assertions vs screenshots vs unexecuted review items")
    report.limitation("Parallel scenarios use per-session ScriptedTransport doubles via AgentSessionHost.transport_factory; no real model call and no network request.")
    report.limitation("Automated operation, assertions and screenshots in the parallel scenarios are NOT human visual review; manual visual review is listed as not executed.")
    report.check(S7, "automated_assertions_are_not_human_review", True,
                 "This scenario records automatic assertions and saved screenshots only; human visual review is not performed.")

    dialog, transports, host = install_parallel_dialog(ctx)
    watcher = _ModalWatcher(app)
    pet_activation_patched = False
    pet_activation_original = None
    status_seen = {}
    activity_seen = {}
    timeline = []
    order_seq = {"n": 0}
    screenshots = []
    proj_host = None
    orig_prepare = None
    orig_run = None
    saved_instance_patch = {}
    gate_late = None
    gate_stop = None
    gate_hide = None

    def mark(label, **extra):
        order_seq["n"] += 1
        item = {"n": order_seq["n"], "label": label, "t": time.monotonic()}
        item.update(extra)
        timeline.append(item)
        return item

    def feed_text():
        return _feed_text(dialog)

    def select(session_id):
        row = None
        for index in range(dialog.sessions.count()):
            item = dialog.sessions.item(index)
            if str(item.data(Qt.UserRole)) == str(session_id):
                row = index
                break
        if row is None:
            raise AssertionError("session row not found: %s" % session_id)
        dialog.sessions.setCurrentRow(row)
        app.processEvents()
        pump(app, dialog, seconds=0.15)
        ctx.controller = dialog.controller
        ctx.transport = transports.get(str(session_id), ctx.transport)
        return dialog.current is not None and str(dialog.current.id) == str(session_id)

    def session_status(session_id):
        for index in range(dialog.sessions.count()):
            item = dialog.sessions.item(index)
            if str(item.data(Qt.UserRole)) == str(session_id):
                return str(item.data(_SESSION_STATUS_ROLE) or "")
        return None

    def note_status(label, session_id, phase):
        if label and label not in status_seen:
            status_seen[label] = {"session_id": session_id, "phase": phase,
                                  "row_status": session_status(session_id)}

    def session_entries(session_id):
        ctrl = dialog.session_host.peek_controller(str(session_id))
        if ctrl is None and dialog.current is not None and str(dialog.current.id) == str(session_id):
            ctrl = dialog.controller
        if ctrl is None:
            return []
        return list(getattr(getattr(ctrl, "session", None), "entries", []) or [])

    def entries_blob(session_id):
        return json.dumps(session_entries(session_id), ensure_ascii=False, default=str)

    def note_activity(key, session_id=None):
        pump(app, dialog, seconds=0.08)
        state, detail = dialog.activity()
        pet_state = getattr(dialog.pet, "_state", None)
        pet_tip = ""
        try:
            pet_tip = dialog.pet.toolTip()
        except Exception:
            pass
        activity_seen[key] = {"state": state, "detail": detail, "pet_state": pet_state,
                              "pet_tooltip": pet_tip, "session_id": session_id}
        return activity_seen[key]

    def expect_check(scenario, name, condition, detail=""):
        return report.check(scenario, name, bool(condition), str(detail)[:1500])

    def take_shot(scenario, name, widget):
        path = report.screenshot(scenario, name, widget)
        if path is not None:
            screenshots.append(str(path))
        return path

    def current_modal_count():
        return watcher.count()

    try:
        # ------------------------------------------------------------- panel + A/B setup
        # The desktop automation may run without foreground activation; keep the real pet
        # visibility logic but treat the app as active so the pet surface can be exercised.
        pet_activation_original = dialog.pet._app_active
        dialog.pet._app_active = lambda: True
        pet_activation_patched = True
        report.environment["parallel_pet_app_active_override"] = pet_activation_patched

        sid_a = str(dialog.current.id)
        ctrl_a = dialog.controller
        tr_a = transports[sid_a]
        set_policy_ui(dialog, ctrl_a, "auto", app)
        set_work_mode_ui(dialog, ctrl_a, "authoring", app)

        proj_host = window.project_host
        plugin_id = "parallel_selftest_demo"
        plugin_name = "并行会话自测演示"
        tests = selftest_files()
        manifest_text = json.dumps(
            plugin_manifest(plugin_id, name=plugin_name, version="1.0.0",
                            description="parallel session acceptance plugin"),
            ensure_ascii=False, indent=2)
        entry_text = plugin_entry(initial=35, tag="parallel")
        proj_host.store  # ensure store available

        def writer(path, content, request_id):
            def make(_body):
                try:
                    baseline = proj_host.store.digest(plugin_id, path)
                except Exception:
                    try:
                        baseline = proj_host.store.digest(plugin_id)
                    except Exception:
                        baseline = ""
                return tool_reply("write_project_file", {
                    "project_id": plugin_id, "path": path, "content": content,
                    "baseline": baseline, "request_id": request_id})
            return make

        tr_a.push(writer("plugin.json", manifest_text, "par-a-w-manifest"))
        tr_a.push(writer("README.md", "# 并行会话自测演示\n", "par-a-w-readme"))
        tr_a.push(writer("entry.py", entry_text, "par-a-w-entry"))
        tr_a.push(writer("tests/selftest.py", tests["tests/selftest.py"], "par-a-w-test-py"))
        tr_a.push(writer("tests/selftest.json", tests["tests/selftest.json"], "par-a-w-test-json"))
        tr_a.push(answer("A 工程已创建，可以开始插件自测。"))
        send_text(dialog, ctrl_a, "A 会话：创建插件工程并准备自测", app,
                  until=lambda: ctrl_a.snapshot().get("state") == "done", timeout=25)
        pump(app, dialog, seconds=0.1)
        writes = entries_of(ctrl_a, kind="tool", name="write_project_file")[-5:]
        setup_ok = (len(writes) == 5 and all((w.get("result") or {}).get("ok") for w in writes)
                    and str(ctrl_a.project_id) == plugin_id)
        if not setup_ok and str(ctrl_a.project_id) != plugin_id:
            try:
                dialog._continue_project(plugin_id)
                pump(app, dialog, seconds=0.1)
            except Exception:
                pass
        expect_check(S1, "setup.a_project_created_and_bound",
                     setup_ok or str(ctrl_a.project_id) == plugin_id,
                     "writes=%r project_id=%r" % (
                         [(w.get("args") or {}).get("path") for w in writes], ctrl_a.project_id))

        wse2_sid = str(ctx.sources["wse2"])
        second_sid = str(ctx.sources["second"])
        if str(window.source_manager.active_id) != wse2_sid:
            try:
                if hasattr(window, "activate_source"):
                    window.activate_source(wse2_sid)
                elif hasattr(window.source_manager, "set_active"):
                    window.source_manager.set_active(wse2_sid)
            except Exception:
                pass
            pump(app, None, until=lambda: (str(window.source_manager.active_id) == wse2_sid
                                           and bool(window._render_exact_ready
                                                    and window.current_render_context)), timeout=60)
        ws = window.left_workspace
        home_pid = getattr(ws, "home_page_id", None)
        if not home_pid or home_pid not in getattr(ws, "page_specs", {}):
            home_pid = next((pid for pid, spec in getattr(ws, "page_specs", {}).items()
                             if str(getattr(spec, "page_kind", "")) == "home"), None)
        if home_pid and home_pid != getattr(ws, "current_page_id", None):
            ws.activate_page(home_pid)
            pump(app, None, seconds=0.2)
        wse2_page = str(window.left_workspace.current_page_id or home_pid or "")
        if not wse2_page:
            raise AssertionError("no current page on the default data source")
        window.selection_controller.page_selections.add(
            wse2_page, CropSelection("3d", ("X", "Y", "E"),
                                     (-1.2, 0.8, -1.2, 0.8, 10.0, 60.0)))
        pump(app, None, seconds=0.1)

        try:
            if hasattr(window, "activate_source"):
                window.activate_source(second_sid)
            elif hasattr(window.source_manager, "set_active"):
                window.source_manager.set_active(second_sid)
        except Exception:
            pass
        pump(app, None, until=lambda: (str(window.source_manager.active_id) == second_sid
                                       and bool(window._render_exact_ready
                                                and window.current_render_context)), timeout=60)
        second_page = str(window.left_workspace.current_page_id or "")
        window.selection_controller.page_selections.add(
            second_page, CropSelection("3d", ("X", "Y", "E"),
                                       (-0.8, 0.6, -1.2, 1.2, -0.6, 0.6)))
        pump(app, None, seconds=0.1)

        pr = window.page_render
        manual_expected = {}
        for name, value in (("s_low", 18), ("s_gamma", 62), ("s_up", 86),
                            ("s_cmap_low", 70), ("s_cmap_high", 930)):
            slider = getattr(pr, name, None)
            if slider is None:
                continue
            lo, hi = int(slider.minimum()), int(slider.maximum())
            slider.setValue(max(lo, min(hi, int(value))))
            try:
                slider.sliderReleased.emit()
            except Exception:
                pass
            manual_expected[name] = int(slider.value())
        selector = getattr(pr, "colormap_selector", None)
        if selector is not None:
            selector.set_colormap("inferno", notify=True)
            manual_expected["combo_cmap"] = selector.current_colormap()
        pump(app, None, seconds=0.35)
        pump(app, dialog, seconds=0.15)

        # Create session B through the real 新建会话 button; the factory attaches its transport.
        dialog.fresh.click()
        pump(app, dialog, seconds=0.15)
        sid_b = str(dialog.current.id)
        ctrl_b = dialog.controller
        tr_b = transports.get(sid_b)
        if tr_b is None:
            tr_b = ScriptedTransport()
            transports[sid_b] = tr_b
            ctrl_b.transport = tr_b
        set_work_mode_ui(dialog, ctrl_b, "analysis", app)
        toggle_source_ui(dialog, ctrl_b, second_sid, True, app)
        target_ok = bool(dialog._choose_target(second_sid, second_page))
        pump(app, dialog, seconds=0.1)
        tr_b.push(tool_reply("describe_page", {
            "source_id": second_sid, "page_id": second_page}))
        tr_b.push(answer("B 已核对另一份数据的当前页。"))
        send_text(dialog, ctrl_b, "B 会话：核对另一份数据的当前页", app,
                  until=lambda: ctrl_b.snapshot().get("state") == "done", timeout=20)
        pump(app, dialog, seconds=0.1)
        b_describe = (entries_of(ctrl_b, kind="tool", name="describe_page")[-1:]
                      or [{}])[0].get("result") or {}
        b_revision = str(b_describe.get("revision") or "")
        expect_check(S1, "setup.b_session_targets_second_source",
                     target_ok and b_describe.get("ok") is True and bool(b_revision),
                     "target_ok=%s describe=%r session=%r" % (
                         target_ok, {k: b_describe.get(k) for k in ("ok", "source_id", "page_id")},
                         ctrl_b.snapshot().get("current_target")))

        # Give A its analysis target/page revision for the completion drill.
        select(sid_a)
        set_work_mode_ui(dialog, ctrl_a, "analysis", app)
        toggle_source_ui(dialog, ctrl_a, wse2_sid, True, app)
        toggle_source_ui(dialog, ctrl_a, second_sid, False, app)
        a_target_ok = bool(dialog._choose_target(wse2_sid, wse2_page))
        pump(app, dialog, seconds=0.1)
        tr_a.push(tool_reply("describe_page", {
            "source_id": wse2_sid, "page_id": wse2_page}))
        tr_a.push(answer("A 已核对 WSe2 分析页面。"))
        send_text(dialog, ctrl_a, "A 会话：核对默认数据页面", app,
                  until=lambda: ctrl_a.snapshot().get("state") == "done", timeout=20)
        pump(app, dialog, seconds=0.1)
        a_describe = (entries_of(ctrl_a, kind="tool", name="describe_page")[-1:]
                      or [{}])[0].get("result") or {}
        wse2_revision = str(a_describe.get("revision") or "")
        select(sid_b)
        pump(app, dialog, seconds=0.12)
        expect_check(S1, "setup.a_analysis_target_ready",
                     a_target_ok and a_describe.get("ok") is True and bool(wse2_revision),
                     "target_ok=%s describe=%r target=%r" % (
                         a_target_ok, {k: a_describe.get(k) for k in ("ok", "source_id", "page_id")},
                         ctrl_a.snapshot().get("current_target")))

        baseline = _view_snapshot(window, second_sid, second_page)
        take_shot(S2, "parallel_B_manual_color_before.png", window)
        expect_check(S2, "setup.b_view_ready_with_manual_colour_and_selection",
                     baseline["source"] == second_sid and baseline["page"] == second_page and
                     baseline["render_ready"] and baseline["digest"] != "" and
                     baseline["manual"].get("colormap") == "inferno" and
                     len(baseline["selection"].get("entries") or []) == 1 and
                     baseline["image"] != "",
                     "source=%r page=%r views=%r active=%r zoomed=%r selection=%r manual=%r digest=%r image=%r" % (
                         baseline["source"], baseline["page"], baseline["views"], baseline["active_view"],
                         baseline["zoomed"], baseline["selection"], baseline["manual"], baseline["digest"],
                         baseline["image"][:16]))
        setup_extra = {
            "pet_activation_patched": pet_activation_patched,
            "active_source": str(window.source_manager.active_id),
            "b_page": second_page,
            "wse2_page": wse2_page,
            "views": list(baseline["views"]),
            "manual_expected": manual_expected,
        }
        mark("setup.ready", **setup_extra)

        # ------------------------------------------------------------- Section 1: overlap
        try:
            # Slow self-test: when the machine isolation verdict does not match, the real
            # restricted runner returns not_run immediately. Keep that honest not_run receipt
            # but route it through the deferred background stage with a controlled wait so the
            # real TaskController/JobRunner concurrency can be observed deterministically.
            saved_instance_patch = {}
            for name in ("prepare_test_project", "run_test_project_cases"):
                if name in proj_host.__dict__:
                    saved_instance_patch[name] = proj_host.__dict__[name]
            orig_prepare = proj_host.prepare_test_project
            orig_run = proj_host.run_test_project_cases
            selftest_started = threading.Event()
            selftest_release = threading.Event()
            selftest_times = {}

            def slow_prepare(args):
                receipt, plan = orig_prepare(args)
                if plan is not None:
                    return receipt, plan
                if isinstance(receipt, dict) and receipt.get("error_code") == "isolation_unavailable":
                    pid = str((args or {}).get("project_id") or "")
                    info = proj_host.store.get(pid)
                    req = (args or {}).get("request_id")
                    base = {"project_id": pid, "version": str(info.version),
                            "digest": str(info.digest)}
                    if req:
                        base["request_id"] = req
                    synthetic_plan = SimpleNamespace(
                        project_id=pid, version=str(info.version), digest=str(info.digest),
                        base=base, args=dict(args or {}), request_id=str(req or ""),
                        files={}, declaration={"cases": []}, roots=[], _parallel_synth=True)
                    return None, synthetic_plan
                return receipt, plan

            def slow_run(plan, *, cancel_token=None, progress=None):
                selftest_times["start"] = time.monotonic()
                selftest_started.set()
                while not selftest_release.wait(timeout=0.02):
                    if cancel_token is not None and getattr(cancel_token, "is_set", lambda: False)():
                        selftest_times["cancelled"] = time.monotonic()
                        return {"cancelled": True, "samples": [], "ran_any": False,
                                "launch_failed": False, "total": 0}
                    if time.monotonic() - selftest_times["start"] > 25.0:
                        break
                if getattr(plan, "_parallel_synth", False):
                    selftest_times["end"] = time.monotonic()
                    return {"runner_error": "isolation_unavailable", "samples": [],
                            "ran_any": False, "launch_failed": True,
                            "cancelled": False, "total": 0}
                result = orig_run(plan, cancel_token=cancel_token, progress=progress)
                selftest_times["end"] = time.monotonic()
                return result

            proj_host.prepare_test_project = slow_prepare
            proj_host.run_test_project_cases = slow_run

            select(sid_a)
            set_work_mode_ui(dialog, ctrl_a, "authoring", app)
            tr_a.push(tool_reply("test_project", {
                "project_id": plugin_id, "request_id": "par-a-selftest-1"}))
            tr_a.push(answer("A 的插件自测流程已返回。"))
            mark("A.send", session=sid_a)
            send_text(dialog, ctrl_a, "A 运行插件自测（慢任务）", app)
            started = wait_until(app, dialog, lambda: selftest_started.is_set(), timeout=15)
            mark("A.selftest_started", started=bool(started),
                 state=str(ctrl_a.snapshot().get("state")))
            note_status(session_status(sid_a), sid_a, "section1.selftest_running")
            a_state_at_start = str(ctrl_a.snapshot().get("state"))
            select(sid_b)
            mark("B.selected", state_b=str(ctrl_b.snapshot().get("state")))
            pump(app, dialog, seconds=0.1)
            a_active_while_b_current = (ctrl_a.snapshot().get("state") not in ("done", "stopped", "paused")
                                        and not selftest_release.is_set())
            note_activity("running_summary", sid_b)

            tr_b.push(tool_reply("run_selection_edc", {
                "source_id": second_sid, "page_id": second_page,
                "revision": b_revision, "request_id": "par-b-edc-1", "register": False}))
            tr_b.push(answer("B 已完成另一份数据的选区 EDC 汇总。"))
            mark("B.send", session=sid_b)
            send_text(dialog, ctrl_b, "B 处理另一份数据：对选区做 EDC 汇总", app,
                      until=lambda: ctrl_b.snapshot().get("state") == "done", timeout=25)
            pump(app, dialog, seconds=0.1)
            mark("B.answer_received", state_a=str(ctrl_a.snapshot().get("state")),
                 selftest_release=bool(selftest_release.is_set()))
            b_edc = (entries_of(ctrl_b, kind="tool", name="run_selection_edc")[-1:]
                     or [{}])[0].get("result") or {}
            b_reply = ""
            for entry in current_entries(ctrl_b):
                if isinstance(entry, dict) and entry.get("kind") == "assistant":
                    b_reply = str(entry.get("text") or "")
            a_still_running_when_b_done = (str(ctrl_a.snapshot().get("state")) not in ("done", "stopped", "paused")
                                           and not selftest_release.is_set())
            expect_check(S1, "b_finished_while_a_not_finished",
                         started and a_active_while_b_current and a_still_running_when_b_done and
                         b_edc.get("ok") is True and bool(b_edc.get("curves")) and
                         "B 已完成另一份数据的选区 EDC 汇总。" in b_reply and
                         ctrl_b.snapshot().get("state") == "done",
                         "started=%s a_state_at_start=%r a_state_when_b_done=%r b_receipt=%r b_reply=%r" % (
                             started, a_state_at_start, ctrl_a.snapshot().get("state"),
                             {k: b_edc.get(k) for k in ("ok", "curves", "point_count", "error_code")},
                             b_reply))
            expect_check(S1, "b_reply_and_a_text_do_not_cross_sessions",
                         "B 已完成另一份数据的选区 EDC 汇总。" not in entries_blob(sid_a) and
                         "A 运行插件自测（慢任务）" not in feed_text() and
                         "A 的插件自测流程已返回。" not in feed_text() and
                         "B 处理另一份数据：对选区做 EDC 汇总" not in entries_blob(sid_a),
                         "b_feed_has_a=%s a_entries_has_b=%s" % (
                             "A 的插件自测流程已返回。" in feed_text(),
                             "B 已完成另一份数据的选区 EDC 汇总。" in entries_blob(sid_a)))
            mark("A.release")
            selftest_release.set()
            done_a = wait_until(app, dialog,
                                lambda: ctrl_a.snapshot().get("state") == "done", timeout=25)
            pump(app, dialog, seconds=0.15)
            mark("A.answer_received", state=str(ctrl_a.snapshot().get("state")))
            a_reply = ""
            for entry in current_entries(ctrl_a):
                if isinstance(entry, dict) and entry.get("kind") == "assistant":
                    a_reply = str(entry.get("text") or "")
            a_test = (entries_of(ctrl_a, kind="tool", name="test_project")[-1:]
                      or [{}])[0].get("result") or {}
            t_start = selftest_times.get("start")
            t_end = selftest_times.get("end")
            t_b_sent = next((item["t"] for item in timeline if item["label"] == "B.send"), 0.0)
            t_b_answer = next((item["t"] for item in timeline if item["label"] == "B.answer_received"), 0.0)
            overlap_order = (bool(t_start and t_end and t_b_sent and t_b_answer)
                             and t_start < t_b_sent < t_b_answer <= t_end)
            expect_check(S1, "overlap_proven_by_ordered_timeline",
                         overlap_order and done_a and "A 的插件自测流程已返回。" in a_reply,
                         "order=%s times=%r done_a=%s a_reply=%r test_status=%r receipt=%r" % (
                             [(item["label"], round(item["t"] - t_start, 3) if t_start else None)
                              for item in timeline if item["label"] in
                              ("A.selftest_started", "B.send", "B.answer_received", "A.release", "A.answer_received")],
                             {"start": t_start, "b_sent": t_b_sent, "b_answer": t_b_answer, "end": t_end},
                             done_a, a_reply, a_test.get("status"),
                             {k: a_test.get(k) for k in ("ok", "status", "error_code")}))
            if a_test.get("status") == "passed":
                report.check(S1, "restricted_selftest.runner_executed", True,
                             "test_project status=passed samples=%r" % (a_test.get("samples"),))
            else:
                report.skip(S1, "restricted_selftest.runner_executed",
                            "test_project status=%r error_code=%r detail=%r；机器隔离判定与当前版本不匹配，"
                            "脚本用受控后台延迟模拟慢自测阶段，未真正运行受限合成测试" % (
                                a_test.get("status"), a_test.get("error_code"), a_test.get("detail")))
            snap_now = _view_snapshot(window, second_sid, second_page)
            diff = _view_diff(baseline, snap_now)
            expect_check(S2, "b_view_unchanged.after_overlap", not diff,
                         "diff_keys=%r manual=%r selection=%r digest=%r" % (
                             sorted(diff), snap_now.get("manual"), snap_now.get("selection"),
                             snap_now.get("digest")))
            take_shot(S1, "parallel_overlap_B_done_A_running.png", dialog)
        finally:
            selftest_release.set()
            for name, value in (("prepare_test_project", orig_prepare),
                                ("run_test_project_cases", orig_run)):
                if name in saved_instance_patch:
                    proj_host.__dict__[name] = saved_instance_patch[name]
                elif name in proj_host.__dict__:
                    del proj_host.__dict__[name]

        # ------------------------------------------------------------- Section 2: four A outcomes
        select(sid_b)
        pump(app, dialog, seconds=0.1)
        baseline = _view_snapshot(window, second_sid, second_page)
        take_shot(S2, "parallel_B_manual_color_before_outcomes.png", window)

        def b_unchanged_check(label):
            snap_now = _view_snapshot(window, second_sid, second_page)
            diff = _view_diff(baseline, snap_now)
            expect_check(S2, "b_view_unchanged." + label, not diff,
                         "diff_keys=%r source=%r page=%r views=%r active=%r manual=%r selection=%r digest=%r image=%r" % (
                             sorted(diff), snap_now.get("source"), snap_now.get("page"),
                             snap_now.get("views"), snap_now.get("active_view"),
                             snap_now.get("manual"), snap_now.get("selection"),
                             snap_now.get("digest"), str(snap_now.get("image"))[:16]))
            return snap_now

        # (a) A completes with a result page in the background (B remains current).
        select(sid_a)
        set_work_mode_ui(dialog, ctrl_a, "analysis", app)
        if not bool(dialog._choose_target(wse2_sid, wse2_page)):
            toggle_source_ui(dialog, ctrl_a, wse2_sid, True, app)
            toggle_source_ui(dialog, ctrl_a, second_sid, False, app)
            dialog._choose_target(wse2_sid, wse2_page)
            pump(app, dialog, seconds=0.1)
        tr_a.push(tool_reply("run_selection_edc", {
            "source_id": wse2_sid, "page_id": wse2_page, "revision": wse2_revision,
            "request_id": "par-a-edc-done", "register": True}))
        tr_a.push(answer("A 已完成分析并登记了结果页。"))
        send_text(dialog, ctrl_a, "A 完成演练：对 WSe2 选区做 EDC 并登记结果页", app)
        select(sid_b)
        done_wait = wait_until(app, dialog,
                               lambda: ctrl_a.snapshot().get("state") == "done" and
                               any(n.get("code") == "result_ready" for n in notices(ctrl_a)),
                               timeout=25)
        pump(app, dialog, seconds=0.15)
        done_receipt = (entries_of(ctrl_a, kind="tool", name="run_selection_edc")[-1:]
                        or [{}])[0].get("result") or {}
        result_page_id = str(done_receipt.get("result_page_id") or "")
        a_done_notice = next((n for n in notices(ctrl_a) if n.get("code") == "result_ready"), {})
        owner = None
        try:
            owner = window.source_manager.owner_of(result_page_id)
        except Exception:
            owner = None
        expect_check(S2, "a_completed_with_result_page",
                     done_wait and done_receipt.get("ok") is True and bool(result_page_id) and
                     str(owner) == wse2_sid and bool(a_done_notice.get("result_page_id")) and
                     "A 已完成分析并登记了结果页。" in json.dumps(current_entries(ctrl_a), ensure_ascii=False),
                     "wait=%s receipt=%r owner=%r notice=%r" % (
                         done_wait, {k: done_receipt.get(k) for k in ("ok", "result_page_id", "curves", "error_code")},
                         owner, {k: a_done_notice.get(k) for k in ("code", "text", "result_page_id")}))
        b_unchanged_check("after_a_completed")
        note_status(session_status(sid_a), sid_a, "section2.a_completed")
        unread_ids = {str(item.get("session_id")) for item in dialog.unread_sessions()
                      if isinstance(item, dict)}
        expect_check(S2, "a_completion_marked_in_A_only",
                     session_status(sid_a) == _SESSION_STATUS_DONE and
                     sid_a in unread_ids and
                     (dialog.session_summary(sid_a) or {}).get("unread") is True and
                     (dialog.session_summary(sid_b) or {}).get("unread") is not True and
                     "A 已完成分析并登记了结果页。" not in feed_text() and
                     "result_ready" not in json.dumps([{"code": n.get("code")} for n in notices(
                         dialog.session_host.peek_controller(sid_b) or ctrl_b)], ensure_ascii=False) and
                     not _visible_result_buttons(dialog),
                     "status_a=%r unread_list=%r summary_a=%r summary_b=%r b_feed_has_a=%s b_result_buttons=%d" % (
                         session_status(sid_a), dialog.unread_sessions(),
                         dialog.session_summary(sid_a), dialog.session_summary(sid_b),
                         "A 已完成分析并登记了结果页。" in feed_text(),
                         len(_visible_result_buttons(dialog))))
        unread_activity = note_activity("unread_summary", sid_b)
        expect_check(S3, "pet_summary.unread_completed",
                     unread_activity["state"] == "unread" and
                     "1 个会话已完成" in unread_activity["detail"] and
                     unread_activity["pet_state"] == "unread" and
                     "1 个会话已完成" in unread_activity["pet_tooltip"],
                     str(unread_activity))
        take_shot(S2, "parallel_B_feed_after_A_completed.png", dialog)

        select(sid_a)
        pump(app, dialog, seconds=0.15)
        a_feed_done = feed_text()
        result_buttons = _visible_result_buttons(dialog)
        result_button = result_buttons[0] if result_buttons else None
        expect_check(S2, "a_result_entry_only_in_A",
                     "A 已完成分析并登记了结果页。" in a_feed_done and
                     result_button is not None and result_button.text() == "查看结果" and
                     len(result_buttons) == 1 and
                     str((a_done_notice or {}).get("result_page_id")) == result_page_id and
                     "B 已完成另一份数据的选区 EDC 汇总。" not in a_feed_done,
                     "result_buttons=%r feed_has_reply=%s notice_pid=%r result_pid=%r" % (
                         [b.text() for b in result_buttons],
                         "A 已完成分析并登记了结果页。" in a_feed_done,
                         a_done_notice.get("result_page_id"), result_page_id))
        take_shot(S2, "parallel_A_result_entry.png", dialog)
        a_unread_after_view = (dialog.session_summary(sid_a) or {}).get("unread")
        unread_ids_after_view = {str(item.get("session_id")) for item in dialog.unread_sessions()
                                 if isinstance(item, dict)}
        expect_check(S3, "background_completion_mark_cleared_on_view",
                     a_unread_after_view is False and sid_a not in unread_ids_after_view,
                     "summary_a=%r unread=%r status=%r" % (
                         dialog.session_summary(sid_a), dialog.unread_sessions(), session_status(sid_a)))
        select(sid_b)
        pump(app, dialog, seconds=0.12)
        expect_check(S2, "a_result_entry_not_in_B",
                     bool(result_page_id) and not _visible_result_buttons(dialog) and
                     result_page_id not in entries_blob(sid_b) and
                     "A 已完成分析并登记了结果页。" not in feed_text(),
                     "result_buttons=%d result_pid=%r b_entries_has_pid=%s b_feed_has_reply=%s" % (
                         len(_visible_result_buttons(dialog)), result_page_id,
                         bool(result_page_id) and result_page_id in entries_blob(sid_b),
                         "A 已完成分析并登记了结果页。" in feed_text()))
        b_unchanged_check("after_viewing_A_completion")

        question_prompt = str((question_args.get("questions") or [{}])[0].get("prompt") or "")
        # (b) A waits for user confirmation (question card), B stays usable, no modal.
        select(sid_a)
        tr_a.push(tool_reply("ask_user", question_args))
        send_text(dialog, ctrl_a, "A 演练二：下一步用哪种汇总方式？", app)
        select(sid_b)
        waiting_ok = wait_until(app, dialog,
                                lambda: ctrl_a.snapshot().get("state") == "waiting_answer" and
                                bool(ctrl_a.snapshot().get("pending_cards")),
                                timeout=20)
        pump(app, dialog, seconds=0.15)
        a_pending = list(ctrl_a.snapshot().get("pending_cards") or [])
        old_question_card_id = str(a_pending[0]) if a_pending else ""
        a_card_payload = (getattr(ctrl_a, "_cards", {}) or {}).get(old_question_card_id, {})
        note_status(session_status(sid_a), sid_a, "section2.a_waiting_answer")
        waiting_activity = note_activity("waiting_summary", sid_b)
        expect_check(S2, "a_waiting_for_confirmation_without_modal",
                     waiting_ok and session_status(sid_a) == _SESSION_STATUS_WAITING and
                     old_question_card_id != "" and
                     str(a_card_payload.get("session_id") or "") == sid_a and
                     any(str(item.get("session_id")) == sid_a
                         for item in dialog.waiting_sessions()) and
                     (not question_prompt or question_prompt not in feed_text()) and
                     old_question_card_id not in json.dumps(
                         [{"code": n.get("code"), "text": n.get("text")}
                          for n in notices(dialog.session_host.peek_controller(sid_b) or ctrl_b)],
                         ensure_ascii=False) and
                     card_widget(dialog, old_question_card_id) is None and
                     current_modal_count() == 0,
                     "waiting=%s status_a=%r card=%r card_sid=%r waiting_sessions=%r modal_count=%d" % (
                         waiting_ok, session_status(sid_a), old_question_card_id,
                         a_card_payload.get("session_id"), dialog.waiting_sessions(),
                         current_modal_count()))
        expect_check(S3, "pet_summary.waiting_for_confirmation",
                     waiting_activity["state"] == "waiting" and
                     "1 个会话在等你确认" in waiting_activity["detail"] and
                     waiting_activity["pet_state"] == "waiting" and
                     "1 个会话在等你确认" in waiting_activity["pet_tooltip"],
                     str(waiting_activity))
        take_shot(S2, "parallel_B_while_A_waiting.png", dialog)
        take_shot(S3, "parallel_pet_waiting.png", dialog.pet)
        b_unchanged_check("after_a_waiting")

        select(sid_a)
        question_card, question_widget = wait_card(app, dialog, ctrl_a, "question", "open", timeout=15)
        note_status(session_status(sid_a), sid_a, "section2.a_waiting_answer_viewed")
        expect_check(S2, "a_confirm_card_only_in_A",
                     question_card is not None and str(question_card.get("id")) == old_question_card_id and
                     str(question_card.get("session_id") or "") == sid_a and
                     (not question_prompt or any(question_prompt in text for text in text_of_labels(question_widget))),
                     "card=%r labels=%r" % (
                         {k: question_card.get(k) for k in ("id", "kind", "status", "session_id")},
                         text_of_labels(question_widget)[:6]))
        take_shot(S2, "parallel_A_question_card.png", question_widget)
        # End the waiting drill by stopping A from the real stop control.
        dialog.go.click()
        pump(app, dialog, seconds=0.15)
        stopped_wait = wait_until(app, dialog,
                                  lambda: ctrl_a.snapshot().get("state") == "stopped", timeout=10)
        old_question_status = (latest_card_from_dialog(dialog, "question") or {}).get("status")
        expect_check(S2, "waiting_drill_ended_by_stop",
                     stopped_wait and ctrl_a.snapshot().get("pending_cards") == [] and
                     old_question_status in ("superseded", "cancelled", "declined"),
                     "state=%r pending=%r card_status=%r" % (
                         ctrl_a.snapshot().get("state"), ctrl_a.snapshot().get("pending_cards"),
                         old_question_status))
        select(sid_b)
        b_unchanged_check("after_a_waiting_stopped")

        # (c) A is stopped while a slow model request is in flight; late reply is discarded.
        select(sid_a)
        gate_stop = threading.Event()
        tr_a.gate = gate_stop
        tr_a.entered.clear()
        tr_a.push(answer("A 迟到回复：停止后不应写入会话。"))
        send_text(dialog, ctrl_a, "A 演练三：慢请求进行中", app)
        entered = wait_until(app, dialog, lambda: tr_a.entered.is_set(), timeout=10)
        select(sid_b)
        a_running_stop = (str(ctrl_a.snapshot().get("state")) not in ("done", "stopped", "paused")
                          and ctrl_a.snapshot().get("running"))
        note_status(session_status(sid_a), sid_a, "section2.a_stopping_running")
        expect_check(S2, "a_running_before_stop",
                     entered and a_running_stop and
                     "A 迟到回复：停止后不应写入会话。" not in entries_blob(sid_a),
                     "entered=%s state=%r status_a=%r" % (
                         entered, ctrl_a.snapshot().get("state"), session_status(sid_a)))
        select(sid_a)
        dialog.go.click()
        stopped_ok = wait_until(app, dialog,
                                lambda: ctrl_a.snapshot().get("state") == "stopped", timeout=10)
        select(sid_b)
        gate_stop.set()
        tr_a.gate = None
        pump(app, dialog, seconds=0.35)
        expect_check(S2, "a_stopped_and_late_reply_discarded",
                     stopped_ok and ctrl_a.snapshot().get("state") == "stopped" and
                     "A 迟到回复：停止后不应写入会话。" not in entries_blob(sid_a) and
                     "A 迟到回复：停止后不应写入会话。" not in entries_blob(sid_b) and
                     "A 迟到回复：停止后不应写入会话。" not in feed_text(),
                     "stopped=%s state=%r late_in_a=%s late_in_b=%s modal_count=%d" % (
                         stopped_ok, ctrl_a.snapshot().get("state"),
                         "A 迟到回复：停止后不应写入会话。" in entries_blob(sid_a),
                         "A 迟到回复：停止后不应写入会话。" in entries_blob(sid_b),
                         current_modal_count()))
        b_unchanged_check("after_a_stopped")

        # (d) A fails (request error leaves the task paused with a failure notice).
        select(sid_a)
        def boom(_body):
            raise RuntimeError("parallel window drill: simulated model failure")
        tr_a.push(boom)
        send_text(dialog, ctrl_a, "A 演练四：模型请求异常", app)
        select(sid_b)
        failed_ok = wait_until(app, dialog,
                               lambda: ctrl_a.snapshot().get("state") == "paused" and
                               any(n.get("code") == "operation_failed" for n in notices(ctrl_a)),
                               timeout=20)
        pump(app, dialog, seconds=0.15)
        failure_notices = [n for n in notices(ctrl_a) if n.get("code") == "operation_failed"]
        failure_text = str((failure_notices[-1] if failure_notices else {}).get("text") or "")
        note_status(session_status(sid_a), sid_a, "section2.a_failed_paused")
        expect_check(S2, "a_failed_with_notice_and_paused_state",
                     failed_ok and session_status(sid_a) == _SESSION_STATUS_PAUSED and
                     bool(failure_text) and "模型请求未完成" in failure_text and
                     "A 演练四：模型请求异常" not in feed_text() and
                     current_modal_count() == 0,
                     "state=%r status_a=%r notice=%r modal_count=%d" % (
                         ctrl_a.snapshot().get("state"), session_status(sid_a), failure_text,
                         current_modal_count()))
        b_unchanged_check("after_a_failed")
        take_shot(S2, "parallel_B_after_A_outcomes.png", window)
        take_shot(S2, "parallel_B_dialog_after_A_outcomes.png", dialog)
        select(sid_a)
        pump(app, dialog, seconds=0.1)
        take_shot(S2, "parallel_A_failure_notice.png", dialog)
        dialog.go.click()  # stop paused task to leave A idle for the next sections
        pump(app, dialog, seconds=0.12)
        select(sid_b)
        b_unchanged_check("after_all_four_outcomes")
        expect_check(S2, "no_blocking_modal_during_four_outcomes",
                     current_modal_count() == 0,
                     "modal_events=%r" % (watcher.events,))
        expect_check(S2, "b_feed_has_no_A_reply_card_or_result",
                     "A 已完成分析并登记了结果页。" not in feed_text() and
                     (not question_prompt or question_prompt not in feed_text()) and
                     "A 演练四：模型请求异常" not in feed_text() and
                     (not result_page_id or result_page_id not in entries_blob(sid_b)) and
                     (not old_question_card_id or old_question_card_id not in entries_blob(sid_b)) and
                     not _visible_result_buttons(dialog) and
                     card_widget(dialog, old_question_card_id) is None,
                     "b_feed_has_reply=%s b_feed_has_question=%s b_has_pid=%s b_has_card=%s" % (
                         "A 已完成分析并登记了结果页。" in feed_text(),
                         "继续吗" in feed_text(),
                         result_page_id in entries_blob(sid_b),
                         old_question_card_id in entries_blob(sid_b)))

        # ------------------------------------------------------------- Section 3: statuses, result entry, pet, modals
        for label in (_SESSION_STATUS_RUNNING, _SESSION_STATUS_WAITING,
                      _SESSION_STATUS_DONE, _SESSION_STATUS_PAUSED):
            expect_check(S3, "session_list.status." + label,
                         label in status_seen,
                         "observed=%r" % (status_seen.get(label),))
        expect_check(S3, "running_summary_pet",
                     activity_seen.get("running_summary", {}).get("state") == "working" and
                     "1 个会话正在运行" in activity_seen.get("running_summary", {}).get("detail", "") and
                     activity_seen.get("running_summary", {}).get("pet_state") == "working",
                     str(activity_seen.get("running_summary")))
        # Result entry: only clicking 查看结果 switches the main view.
        select(sid_a)
        pump(app, dialog, seconds=0.15)
        buttons_before = _visible_result_buttons(dialog)
        pre_click = _view_snapshot(window, second_sid, second_page)
        main_before = (pre_click["source"], pre_click["page"])
        clicked = False
        if buttons_before:
            buttons_before[0].click()
            clicked = True
        switched = wait_until(app, dialog, lambda: (
            str(window.source_manager.active_id) == wse2_sid and
            str(window.left_workspace.current_page_id) == result_page_id and
            bool(window._render_exact_ready and window.current_render_context)), timeout=20)
        pump(app, dialog, seconds=0.15)
        main_after = (str(window.source_manager.active_id),
                      str(window.left_workspace.current_page_id))
        expect_check(S3, "result_entry_only_switches_main_view_on_click",
                     clicked and main_before == (second_sid, second_page) and
                     switched and main_after == (wse2_sid, result_page_id) and
                     bool(window.left_workspace.view_for_page(result_page_id)),
                     "clicked=%s main_before=%r main_after=%r result_page=%r view=%r" % (
                         clicked, main_before, main_after, result_page_id,
                         window.left_workspace.view_for_page(result_page_id)))
        take_shot(S3, "parallel_result_open.png", window)
        expect_check(S3, "no_blocking_modal_overall",
                     current_modal_count() == 0,
                     "modal_events=%r" % (watcher.events,))
        select(sid_b)
        pump(app, dialog, seconds=0.1)

        # ------------------------------------------------------------- Section 4: drafts, identity, old cards
        select(sid_a)
        draft_a = "A 草稿：等待确认后再发送"
        dialog.prompt.setPlainText(draft_a)
        app.processEvents()
        pump(app, dialog, seconds=0.08)
        select(sid_b)
        draft_b = "B 草稿：保留手动调色后核对选区"
        dialog.prompt.setPlainText(draft_b)
        app.processEvents()
        pump(app, dialog, seconds=0.08)
        drafts_ok = True
        draft_evidence = {}
        for index in range(3):
            select(sid_a)
            got_a = dialog.prompt.toPlainText()
            host_draft_a = dialog.session_host.draft_for(sid_a)
            select(sid_b)
            got_b = dialog.prompt.toPlainText()
            host_draft_b = dialog.session_host.draft_for(sid_b)
            draft_evidence["round%d" % index] = (got_a, got_b, host_draft_a, host_draft_b)
            if got_a != draft_a or got_b != draft_b or host_draft_a != draft_a or host_draft_b != draft_b:
                drafts_ok = False
            if dialog.current is None or str(dialog.current.id) != sid_b or str(dialog.controller.snapshot().get("session_id")) != sid_b:
                drafts_ok = False
        expect_check(S4, "drafts_preserved_per_session_across_switches",
                     drafts_ok, "drafts=%r" % ({k: list(v) for k, v in draft_evidence.items()},))
        # Clear drafts so they do not interfere with later screenshots/state.
        select(sid_a)
        dialog.prompt.setPlainText("")
        select(sid_b)
        dialog.prompt.setPlainText("")
        pump(app, dialog, seconds=0.08)
        expect_check(S4, "session_identifiers_and_card_ownership",
                     str(ctrl_a.snapshot().get("session_id")) == sid_a and
                     str(ctrl_b.snapshot().get("session_id")) == sid_b and
                     str(a_card_payload.get("session_id") or "") == sid_a and
                     (not old_question_card_id or old_question_card_id not in entries_blob(sid_b)) and
                     (not result_page_id or result_page_id not in entries_blob(sid_b)) and
                     "B 已完成另一份数据的选区 EDC 汇总。" not in entries_blob(sid_a) and
                     "A 已完成分析并登记了结果页。" not in entries_blob(sid_b),
                     "sid_a=%r sid_b=%r card_sid=%r b_has_card=%s b_has_result=%s a_has_b_reply=%s" % (
                         ctrl_a.snapshot().get("session_id"), ctrl_b.snapshot().get("session_id"),
                         a_card_payload.get("session_id"),
                         old_question_card_id in entries_blob(sid_b),
                         result_page_id in entries_blob(sid_b),
                         "B 已完成另一份数据的选区 EDC 汇总。" in entries_blob(sid_a)))
        select(sid_a)
        pump(app, dialog, seconds=0.12)
        entries_before_old_card = len(session_entries(sid_a))
        calls_before_old_card = tr_a.calls
        old_live = bool(ctrl_a.is_card_live(old_question_card_id)) if hasattr(ctrl_a, "is_card_live") else False
        dispatch_result = dialog._card_dispatch("approve", old_question_card_id)
        try:
            answer_result = ctrl_a.answer(old_question_card_id, {"q": {"selected": ["a"], "text": ""}})
        except Exception as exc:
            answer_result = {"ok": False, "error": repr(exc)}
        old_widget = card_widget(dialog, old_question_card_id)
        old_buttons = []
        if old_widget is not None:
            old_buttons = [(b.text(), bool(b.isEnabled())) for b in old_widget.findChildren(QAbstractButton)]
        after_state = str(ctrl_a.snapshot().get("state"))
        expect_check(S4, "old_card_is_inert",
                     not old_live and not bool(dispatch_result) and
                     isinstance(answer_result, dict) and not answer_result.get("ok") and
                     after_state == "stopped" and
                     len(session_entries(sid_a)) == entries_before_old_card and
                     tr_a.calls == calls_before_old_card and
                     (old_widget is None or all(not enabled for _text, enabled in old_buttons)),
                     "live=%s dispatch=%r answer=%r state=%r entries=%d->%d buttons=%r calls=%d->%d" % (
                         old_live, dispatch_result, answer_result, after_state,
                         entries_before_old_card, len(session_entries(sid_a)),
                         old_buttons, calls_before_old_card, tr_a.calls))
        select(sid_b)
        pump(app, dialog, seconds=0.1)

        # ------------------------------------------------------------- Section 5: rapid switching + pet hide/restore
        select(sid_a)
        gate_hide = threading.Event()
        calls_before_hide = tr_a.calls
        tr_a.gate = gate_hide
        tr_a.entered.clear()
        tr_a.push(answer("A 切换与隐藏后完成。"))
        send_text(dialog, ctrl_a, "A 切换与隐藏演练：慢请求", app)
        entered_hide = wait_until(app, dialog, lambda: tr_a.entered.is_set(), timeout=10)
        task_a_id = str(getattr(getattr(ctrl_a, "task", None), "id", "") or "")
        select(sid_b)
        pump(app, dialog, seconds=0.1)
        switch_ok = True
        for round_index in range(6):
            if not select(sid_a):
                switch_ok = False
            if dialog.current is None or str(dialog.current.id) != sid_a or dialog.controller is not ctrl_a:
                switch_ok = False
            if str(ctrl_a.snapshot().get("state")) not in ("running", "preparing", "waiting_background"):
                switch_ok = False
            if not select(sid_b):
                switch_ok = False
            if dialog.current is None or str(dialog.current.id) != sid_b or dialog.controller is not ctrl_b:
                switch_ok = False
            if tr_a.calls != calls_before_hide or str(getattr(getattr(ctrl_a, "task", None), "id", "")) != task_a_id:
                switch_ok = False
        controller_debug = [(k, getattr(c, "bound_session_id", None),
                             getattr(getattr(c, "session", None), "id", None),
                             c.snapshot().get("state")) for k, c in dialog.session_host._controllers.items()]
        row_ids = [dialog.sessions.item(i).data(Qt.UserRole) for i in range(dialog.sessions.count())]
        expect_check(S5, "rapid_switching_does_not_interrupt_task",
                     entered_hide and switch_ok and
                     str(ctrl_a.snapshot().get("state")) in ("running", "preparing", "waiting_background") and
                     str(getattr(getattr(ctrl_a, "task", None), "id", "")) == task_a_id and
                     tr_a.calls == calls_before_hide and
                     ctrl_a in dialog.session_host.controllers() and ctrl_b in dialog.session_host.controllers(),
                     "entered=%s switch_ok=%s state=%r task=%r calls=%d->%d controllers=%r rows=%r" % (
                         entered_hide, switch_ok, ctrl_a.snapshot().get("state"), task_a_id,
                         calls_before_hide, tr_a.calls, controller_debug, row_ids))
        # Collapse to pet while A's task keeps running in the background.
        pre_surface = getattr(dialog, "surface", None)
        pre_visible = dialog.isVisible()
        if not pre_visible or pre_surface != "window":
            # Restore a visible window first if the desktop/window manager collapsed or
            # minimised it between steps; record this in the evidence.
            if pre_surface == "pet":
                dialog.expand(locate=False)
            else:
                dialog.showNormal()
            app.processEvents()
            pump(app, dialog, seconds=0.25)
        before_visible = dialog.isVisible()
        dialog.collapse()
        pump(app, dialog, seconds=0.3)
        collapsed_ok = (not dialog.isVisible() and getattr(dialog, "surface", None) == "pet" and
                        bool(getattr(dialog.pet, "_wanted", False)))
        pet_visible = bool(dialog.pet.isVisible())
        pet_state = getattr(dialog.pet, "_state", None)
        pet_detail = dialog.activity()[1] if hasattr(dialog, "activity") else ""
        take_shot(S5, "parallel_pet_working.png", dialog.pet)
        snap_collapsed = _view_snapshot(window, second_sid, second_page)
        diff_collapsed = _view_diff(baseline, snap_collapsed) if snap_collapsed.get("source") == second_sid and snap_collapsed.get("page") == second_page else {}
        expect_check(S5, "collapse_to_pet_keeps_task_running",
                     before_visible and collapsed_ok and pet_visible and pet_state == "working" and
                     str(ctrl_a.snapshot().get("state")) in ("running", "preparing", "waiting_background") and
                     str(getattr(getattr(ctrl_a, "task", None), "id", "")) == task_a_id and
                     tr_a.calls == calls_before_hide,
                     "pre_visible=%s pre_surface=%r visible_before=%s collapsed=%s pet_visible=%s pet_state=%r pet_detail=%r surface=%r wanted=%r state=%r task=%r calls=%d->%d modal_count=%d" % (
                         pre_visible, pre_surface, before_visible, collapsed_ok, pet_visible,
                         pet_state, pet_detail, dialog.surface,
                         getattr(dialog.pet, "_wanted", None), ctrl_a.snapshot().get("state"),
                         task_a_id, calls_before_hide, tr_a.calls, current_modal_count()))
        pump(app, None, seconds=0.45)
        still_running = (str(ctrl_a.snapshot().get("state")) in ("running", "preparing", "waiting_background")
                         and str(getattr(getattr(ctrl_a, "task", None), "id", "")) == task_a_id and
                         tr_a.calls == calls_before_hide)
        # Restore by a real left click on the floating pet.
        QTest.mouseClick(dialog.pet, Qt.LeftButton, pos=dialog.pet.rect().center())
        pump(app, dialog, seconds=0.35)
        restored_ok = (dialog.isVisible() and getattr(dialog, "surface", None) == "window" and
                       not bool(getattr(dialog.pet, "_wanted", False)))
        take_shot(S5, "parallel_after_pet_restore.png", dialog)
        expect_check(S5, "pet_restore_keeps_task_running",
                     still_running and restored_ok and
                     str(ctrl_a.snapshot().get("state")) in ("running", "preparing", "waiting_background") and
                     str(getattr(getattr(ctrl_a, "task", None), "id", "")) == task_a_id and
                     tr_a.calls == calls_before_hide and
                     dialog.current is not None and str(dialog.current.id) == sid_b,
                     "still_running=%s restored=%s visible=%s surface=%r wanted=%r state=%r task=%r calls=%d current=%r modal_count=%d" % (
                         still_running, restored_ok, dialog.isVisible(), dialog.surface,
                         getattr(dialog.pet, "_wanted", None), ctrl_a.snapshot().get("state"),
                         task_a_id, tr_a.calls,
                         dialog.current.id if dialog.current is not None else None,
                         current_modal_count()))
        gate_hide.set()
        tr_a.gate = None
        done_hide = wait_until(app, dialog, lambda: ctrl_a.snapshot().get("state") == "done", timeout=20)
        pump(app, dialog, seconds=0.15)
        expect_check(S5, "task_completes_after_restore",
                     done_hide and "A 切换与隐藏后完成。" in entries_blob(sid_a) and
                     "A 切换与隐藏后完成。" not in entries_blob(sid_b) and
                     current_modal_count() == 0,
                     "done=%s state=%r has_reply_a=%s has_reply_b=%s modal_count=%d" % (
                         done_hide, ctrl_a.snapshot().get("state"),
                         "A 切换与隐藏后完成。" in entries_blob(sid_a),
                         "A 切换与隐藏后完成。" in entries_blob(sid_b),
                         current_modal_count()))

        # ------------------------------------------------------------- Section 6: compatibility + recovery
        # Prepare a session A with a loaded old plugin instance and a pending old approval,
        # plus a session B with an in-flight request (late result) before closing the window.
        select(sid_a)
        pump(app, dialog, seconds=0.1)
        set_policy_ui(dialog, ctrl_a, "auto", app)
        set_work_mode_ui(dialog, ctrl_a, "authoring", app)
        if str(ctrl_a.project_id) != plugin_id:
            try:
                dialog._continue_project(plugin_id)
                pump(app, dialog, seconds=0.1)
            except Exception:
                pass
        tr_a.push(tool_reply("load_project", {
            "project_id": plugin_id, "request_id": "par-old-load"}))
        tr_a.push(answer("插件已加载，等待重开后验证不恢复旧实例。"))
        send_text(dialog, ctrl_a, "A 重开前演练：加载插件工程", app)
        old_load_card, old_load_widget = wait_card(app, dialog, ctrl_a, "permission", "open", timeout=25)
        old_load_widget.allow_button.click()
        loaded_ok = wait_until(app, dialog, lambda: ctrl_a.snapshot().get("state") == "done", timeout=25)
        pump(app, dialog, seconds=0.2)
        load_receipt = (entries_of(ctrl_a, kind="tool", name="load_project")[-1:]
                        or [{}])[0].get("result") or {}
        old_plugin_card = latest_card_from_dialog(dialog, "plugin")
        old_plugin_card_id = str((old_plugin_card or {}).get("id") or "")
        manager = window.plugin_session.manager if getattr(window, "plugin_session", None) is not None else None
        old_record = manager.record(plugin_id) if manager is not None else None
        old_instance = getattr(old_record, "instance", None)
        old_token = ""
        try:
            old_token = str(window.plugin_session.instance_token(plugin_id) or "")
        except Exception:
            old_token = ""
        expect_check(S6, "old_plugin_instance_loaded_before_close",
                     loaded_ok and load_receipt.get("ok") is True and
                     load_receipt.get("status") == "loaded" and old_instance is not None and
                     old_plugin_card_id != "" and bool(old_token),
                     "load=%r message=%r card=%r card_title=%r card_status=%r instance=%r token=%r" % (
                         {k: load_receipt.get(k) for k in ("ok", "status", "version", "error_code")},
                         str(load_receipt.get("message") or "")[:200],
                         old_plugin_card_id, str((old_load_card or {}).get("title") or ""),
                         str((old_load_card or {}).get("status") or ""),
                         type(old_instance).__name__ if old_instance is not None else None,
                         old_token))
        take_shot(S6, "parallel_before_close_plugin_loaded.png", window)

        # Leave A waiting on a permission card (old approval).
        set_policy_ui(dialog, ctrl_a, "ask", app)
        old_write_text = "# 旧审批不应在重开后写入\n"
        tr_a.push(writer("README.md", old_write_text, "par-old-perm-write"))
        send_text(dialog, ctrl_a, "A 演练五：写入说明文件", app)
        old_perm, old_perm_widget = wait_card(app, dialog, ctrl_a, "permission", "open", timeout=20)
        old_perm_id = str(old_perm.get("id") or "")
        old_perm_sid = str(old_perm.get("session_id") or "")
        readme_before = proj_host.store.read(plugin_id, "README.md")
        pump(app, dialog, seconds=0.15)
        expect_check(S6, "old_approval_pending_before_close",
                     old_perm_id != "" and old_perm_sid == sid_a and
                     ctrl_a.snapshot().get("state") == "waiting_permission" and
                     old_perm_id in (ctrl_a.snapshot().get("pending_cards") or []) and
                     current_modal_count() == 0,
                     "card=%r state=%r pending=%r modal=%d" % (
                         old_perm_id, ctrl_a.snapshot().get("state"),
                         ctrl_a.snapshot().get("pending_cards"), current_modal_count()))
        take_shot(S6, "parallel_before_close_old_approval.png", dialog)

        # B has an in-flight request that will deliver a late answer after close.
        select(sid_b)
        pump(app, dialog, seconds=0.1)
        late_text = "B 迟到结果：重开后不应写入或恢复执行。"
        gate_late = threading.Event()
        tr_b.gate = gate_late
        tr_b.entered.clear()
        tr_b.push(answer(late_text))
        send_text(dialog, ctrl_b, "B 重开前演练：迟到结果", app)
        late_entered = wait_until(app, dialog, lambda: tr_b.entered.is_set(), timeout=10)
        expect_check(S6, "late_request_in_flight_before_close",
                     late_entered and ctrl_b.snapshot().get("running") is True and
                     ctrl_b.snapshot().get("state") not in ("done", "stopped", "paused"),
                     "entered=%s state=%r" % (late_entered, ctrl_b.snapshot().get("state")))
        old_dialog = dialog
        old_window = window
        old_ctrl_a, old_ctrl_b = ctrl_a, ctrl_b
        old_tr_b = tr_b

        # Close the real main window (it closes the dialog, controllers and plugin instances),
        # release the late gate, then build a fresh window over the same stores.
        safe_old_window = ctx.window
        try:
            old_window.close()
        except Exception:
            pass
        pump(app, None, seconds=0.35)
        gate_late.set()
        old_tr_b.gate = None
        pump(app, None, seconds=0.3)
        closed_ok = bool(getattr(old_ctrl_a, "closed", False)) and bool(getattr(old_ctrl_b, "closed", False))
        released_ok = old_instance is None or bool(getattr(old_instance, "released", False))
        stored_a = ctx.sessions.load(sid_a)
        stored_b = ctx.sessions.load(sid_b)
        stored_b_blob = json.dumps(
            list(getattr(stored_b, "entries", []) or []), ensure_ascii=False, default=str) if stored_b else ""
        stored_a_task = (getattr(stored_a, "task", None) or {}) if stored_a is not None else {}
        stored_b_task = (getattr(stored_b, "task", None) or {}) if stored_b is not None else {}
        expect_check(S6, "closing_window_saves_paused_tasks_and_releases_plugin_instance",
                     closed_ok and released_ok and
                     str(stored_a_task.get("state")) == "paused" and
                     str(stored_b_task.get("state")) == "paused" and
                     late_text not in stored_b_blob,
                     "closed_a=%s closed_b=%s released=%s a_task=%r b_task=%r late_in_stored_b=%s" % (
                         getattr(old_ctrl_a, "closed", None), getattr(old_ctrl_b, "closed", None),
                         released_ok, stored_a_task.get("state"), stored_b_task.get("state"),
                         late_text in stored_b_blob))

        # Fresh native window + fresh managed dialog (new AgentSessionHost) over the same stores.
        old_dialog = None
        ctx.dialog = None
        ctx.transport = ScriptedTransport()
        helpers = getattr(ctx, "parallel_helpers", {})
        ctx.window = helpers["make_window"](ctx)
        helpers["load_sources_into"](ctx, ctx.window)
        ctx.config = helpers["make_config"](ctx, ctx.window)
        ctx.host = None
        dialog2, transports2, host2 = install_parallel_dialog(ctx)
        pump(app, dialog2, seconds=0.35)
        initial_transport = transports2.get(str(dialog2.current.id)) if dialog2.current is not None else None
        expect_check(S6, "reopened_window_has_no_auto_run",
                     dialog2.current is not None and dialog2.controller is not None and
                     initial_transport is not None and initial_transport.calls == 0 and
                     old_ctrl_a.closed and old_ctrl_b.closed,
                     "initial_sid=%r initial_calls=%s old_closed=%s/%s" % (
                         dialog2.current.id if dialog2.current is not None else None,
                         initial_transport.calls if initial_transport is not None else None,
                         old_ctrl_a.closed, old_ctrl_b.closed))

        def select_in(dlg, session_id):
            row = None
            for index in range(dlg.sessions.count()):
                item = dlg.sessions.item(index)
                if str(item.data(Qt.UserRole)) == str(session_id):
                    row = index
                    break
            if row is None:
                return False
            dlg.sessions.setCurrentRow(row)
            app.processEvents()
            pump(app, dlg, seconds=0.2)
            ctx.dialog = dlg
            ctx.controller = dlg.controller
            return dlg.current is not None and str(dlg.current.id) == str(session_id)

        # Reopen A: old approval card disabled/not live, no auto-run, README unchanged.
        reopen_a = select_in(dialog2, sid_a)
        new_ctrl_a = dialog2.controller
        new_tr_a = transports2.get(sid_a) or ScriptedTransport()
        pump(app, dialog2, seconds=0.25)
        snap_new_a = new_ctrl_a.snapshot() if reopen_a else {}
        old_perm_widget_new = card_widget(dialog2, old_perm_id)
        restored_perm_buttons = []
        if old_perm_widget_new is not None:
            restored_perm_buttons = [(b.text(), bool(b.isEnabled()))
                                     for b in old_perm_widget_new.findChildren(QAbstractButton)]
        old_perm_live = bool(new_ctrl_a.is_card_live(old_perm_id)) if hasattr(new_ctrl_a, "is_card_live") else False
        dispatch_new = dialog2._card_dispatch("approve", old_perm_id)
        try:
            approve_new = new_ctrl_a.approve(old_perm_id)
        except Exception:
            approve_new = False
        pump(app, dialog2, seconds=0.2)
        readme_after = ctx.window.project_host.store.read(plugin_id, "README.md")
        expect_check(S6, "reopen_A_no_auto_run_and_old_approval_inert",
                     reopen_a and str(snap_new_a.get("state")) == "paused" and
                     bool(snap_new_a.get("restorable")) and snap_new_a.get("can_send") is False and
                     new_tr_a.calls == 0 and not old_perm_live and not bool(dispatch_new) and
                     not bool(approve_new) and
                     (old_perm_widget_new is None or all(not enabled for _t, enabled in restored_perm_buttons)) and
                     readme_after == readme_before and
                     readme_after != old_write_text and
                     not dialog2.restore_bar.isHidden(),
                     "reopen=%s state=%r restorable=%r can_send=%r calls=%d live=%s dispatch=%r approve=%r buttons=%r readme_same=%s bar=%s" % (
                         reopen_a, snap_new_a.get("state"), bool(snap_new_a.get("restorable")),
                         snap_new_a.get("can_send"), new_tr_a.calls, old_perm_live,
                         dispatch_new, approve_new, restored_perm_buttons,
                         readme_after == readme_before, not dialog2.restore_bar.isHidden()))
        # Old plugin instance is not restored in the new window; old plugin card cannot restart it.
        new_proj_host = ctx.window.project_host
        new_trial = None
        try:
            new_trial = new_proj_host._trial_status(plugin_id)
        except Exception:
            new_trial = None
        new_token = ""
        try:
            if getattr(ctx.window, "plugin_session", None) is not None:
                new_token = str(ctx.window.plugin_session.instance_token(plugin_id) or "")
        except Exception:
            new_token = ""
        old_card_status = (latest_card_from_dialog(dialog2, "plugin") or {}).get("status")
        trial_state = None if new_trial is None else str(getattr(new_trial, "state", "") or "")
        plugin_restore_ok = (trial_state not in ("running", "starting", "loading") and
                             not new_token and
                             (old_instance is None or bool(getattr(old_instance, "released", False))))
        expect_check(S6, "reopen_A_old_plugin_instance_not_restored",
                     plugin_restore_ok and old_token != new_token,
                     "old_token=%r new_token=%r new_trial_state=%r old_card_status=%r old_released=%r" % (
                         old_token, new_token, trial_state, old_card_status,
                         bool(getattr(old_instance, "released", False)) if old_instance is not None else None))
        take_shot(S6, "parallel_reopen_A_restorable.png", dialog2)

        # Reopen B: late result absent, task paused/restorable, no auto-run.
        reopen_b = select_in(dialog2, sid_b)
        new_ctrl_b = dialog2.controller
        new_tr_b = transports2.get(sid_b) or ScriptedTransport()
        pump(app, dialog2, seconds=0.25)
        snap_new_b = new_ctrl_b.snapshot() if reopen_b else {}
        new_b_blob = entries_blob(sid_b)
        expect_check(S6, "reopen_B_late_result_not_applied_and_no_auto_run",
                     reopen_b and str(snap_new_b.get("state")) == "paused" and
                     bool(snap_new_b.get("restorable")) and snap_new_b.get("can_send") is False and
                     new_tr_b.calls == 0 and late_text not in new_b_blob and
                     late_text not in feed_text(),
                     "reopen=%s state=%r restorable=%r calls=%d late_in_entries=%s late_in_feed=%s" % (
                         reopen_b, snap_new_b.get("state"), bool(snap_new_b.get("restorable")),
                         new_tr_b.calls, late_text in new_b_blob, late_text in feed_text()))
        take_shot(S6, "parallel_reopen_B_restorable.png", dialog2)
        expect_check(S6, "no_blocking_modal_across_parallel_scenario",
                     current_modal_count() == 0,
                     "modal_events=%r" % (watcher.events,))
        ctx.transport = new_tr_b
        ctx.controller = new_ctrl_b

    except Exception:
        traceback.print_exc()
        report.check("Parallel", "parallel.exception", False, traceback.format_exc()[-2500:])
    finally:
        try:
            if watcher is not None:
                watcher.stop()
        except Exception:
            pass
        try:
            if proj_host is not None and orig_prepare is not None:
                for name, value in (("prepare_test_project", orig_prepare),
                                    ("run_test_project_cases", orig_run)):
                    if name in saved_instance_patch:
                        proj_host.__dict__[name] = saved_instance_patch[name]
                    elif name in proj_host.__dict__:
                        del proj_host.__dict__[name]
        except Exception:
            pass
        try:
            if pet_activation_patched and dialog is not None:
                pass
        except Exception:
            pass
        # Record screenshot artefact check and the explicitly unexecuted review item.
        report.check(S7, "screenshots_saved_for_manual_review", bool(screenshots),
                     "count=%d files=%r" % (len(screenshots), [str(Path(p).name) for p in screenshots]))
        report.skip(S7, "human_visual_review",
                    "自动操作、断言与截图不构成人工视觉复核；本轮未执行人工复核，需由验收人查看截图并实际操作窗口")
        if timeline:
            report.check(S1, "timeline.recorded",
                         len(timeline) >= 4,
                         json.dumps(timeline, ensure_ascii=False)[:1500])
