# -*- coding: utf-8 -*-
"""Real-window acceptance for docs/plans/agent-dual-mode.md (phase 8).

Runs on the native Windows graphics platform with a real My3DAnalyzer window, the
real AgentDialog and the real TaskController, but with a scripted offline model
double passed as TaskController(transport=...). No network and no real model call.

Isolation (all temporary, removed on exit; existing module environment overrides):
- QSettings IniFormat redirected by tests.support.environment.isolate_runtime()
- BANDSCOPE_EXTENSION_ROOT  -> <sandbox>/extensions
- BANDSCOPE_AGENT_HOME      -> <sandbox>/agent (sessions and Skills)
- BANDSCOPE_PROJECT_ROOT    -> <sandbox>/plugin-projects
- BANDSCOPE_PERSONAL_ROOT   -> <sandbox>/personal
- BANDSCOPE_AGENT_CREDENTIAL_PREFIX scoped provider prefix (MemoryStore is used,
  so the credential store is never touched)
- BANDSCOPE_ISOLATION_VERDICT points at a copy of the machine's existing verified
  verdict when present (read-only source; never modified). If no valid verdict
  exists, restricted-process checks are recorded as not executed with the reason.

Default data: .local/data/WSe2_step.npz (local only, never leaves this process;
the scripted transport is offline and never reads network or credentials).
Outputs: <output-dir>/report.json and screenshots under <output-dir>/screenshots/.
Default output-dir: .local/outputs/agent-dual-mode/window.

Automated operation, assertions and screenshots are NOT human visual review.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.validation._agent_dual_mode_support import (  # stdlib-only imports
    Report, ScriptedTransport, answer, tool_reply, batch_reply,
    pump, wait_until, make_agent, close_agent, new_session, send_text,
    set_policy_ui, set_work_mode_ui, toggle_source_ui, set_builtin_ui,
    wait_state, wait_card, latest_card_from_dialog, card_widget, current_entries,
    entries_of, notices, notice_codes, text_of_labels, button_texts, scroll_to_card,
    schedule_modal_click, plugin_manifest, plugin_entry, selftest_files,
    external_plugin_files, write_tree_files, snapshot_tree, flush_deferred_deletes,
)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="BandScope Agent dual-mode real-window acceptance")
    parser.add_argument("data", nargs="?", type=Path,
                        default=REPO_ROOT / ".local" / "data" / "WSe2_step.npz",
                        help="Input NPZ (default: .local/data/WSe2_step.npz); local only")
    parser.add_argument("--output-dir", type=Path,
                        default=REPO_ROOT / ".local" / "outputs" / "agent-dual-mode" / "window")
    parser.add_argument("--scenario", action="append", default=None,
                        help="Run only the named scenario(s); may be repeated. "
                             "Names: A01 Cards A03 A05 A06 A07 A08 A09 A10 A13 Parallel")
    parser.add_argument("--_skill-save-probe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not args.data.is_file():
        parser.error("Input data file does not exist: %s" % args.data)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    elif sys.platform == "darwin":
        os.environ.setdefault("QT_QPA_PLATFORM", "cocoa")
    else:
        os.environ.setdefault("QT_QPA_PLATFORM", "xcb")
    return args


def isolate_for_script(args):
    """Isolate settings, extensions, agent home, Skill store and project root."""
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    root = Path(os.environ["BANDSCOPE_EXTENSION_ROOT"]).parent
    os.environ["BANDSCOPE_PROJECT_ROOT"] = str(root / "plugin-projects")
    verdict_dst = Path(os.environ.get("BANDSCOPE_ISOLATION_VERDICT", str(root / "isolation-verdict.json")))
    verdict_src = (Path(os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
                        or (Path.home() / "AppData" / "Local"))
                   / "BandScope" / "isolation" / "verdict.json")
    verdict_origin = "isolated:missing"
    if not verdict_dst.exists() and verdict_src.is_file():
        try:
            verdict_dst.write_bytes(verdict_src.read_bytes())
            verdict_origin = "machine-verdict-read-only-copy"
        except OSError:
            verdict_origin = "machine-verdict-unreadable"
    return root, verdict_origin


# --------------------------------------------------------------------------- checks
def expect(report, scenario, name, condition, detail=""):
    ok = bool(condition)
    report.check(scenario, name, ok, detail if detail else ("true" if ok else "false"))
    return ok


def run_checks(report, scenario, items):
    """items: iterable of (name, condition, detail)."""
    results = []
    for name, condition, *rest in items:
        detail = rest[0] if rest else ""
        results.append(expect(report, scenario, name, condition, detail))
    return all(results)


def safe_cleanup_window(window, app):
    try:
        window.close()
    except Exception:
        pass
    try:
        app.processEvents()
    except Exception:
        pass


# --------------------------------------------------------------------------- window setup
def make_window(ctx):
    from PyQt5.QtWidgets import QApplication
    from bandscope.app.startup import APP_FEEDBACK_STYLE
    from bandscope.app.refactored_app import My3DAnalyzer
    from bandscope.updates.update_settings_dialog import UpdateSettingsPanel

    app = ctx.app
    try:
        app.setStyleSheet(APP_FEEDBACK_STYLE)
    except Exception:
        pass
    with patch("bandscope.app.refactored_app.UpdateController") as updater:
        updater.return_value.create_settings_panel.side_effect = lambda: UpdateSettingsPanel()
        window = My3DAnalyzer()
    try:
        window.update_controller.automatic_check_due = lambda: False
    except Exception:
        pass
    window.resize(1280, 800)
    window.show()
    app.processEvents()
    return window


def load_sources_into(ctx, window):
    from PyQt5.QtCore import QCoreApplication
    from tests.support.view_recipe import synthetic_npz
    app = ctx.app
    data_path = ctx.args.data
    if not window.load_data(str(data_path)):
        raise RuntimeError("window.load_data failed for %s" % data_path)
    pump(app, None, until=lambda: bool(window._render_exact_ready and window.current_render_context),
         timeout=120)
    wse2_sid = window.source_manager.active_id
    synthetic_path = ctx.tmp_root / "second_source.npz"
    if not synthetic_path.exists():
        synthetic_npz(synthetic_path)
    if not window.load_data(str(synthetic_path)):
        raise RuntimeError("window.load_data failed for synthetic second source")
    pump(app, None, until=lambda: bool(window._render_exact_ready and window.current_render_context),
         timeout=60)
    second_sid = window.source_manager.active_id
    sources = {}
    for source in window.source_manager:
        sources[source.session_id] = source
    ctx.sources = {
        "wse2": wse2_sid,
        "second": second_sid,
        "all": list(sources),
        "aliases": {sid: getattr(src, "alias", sid) for sid, src in sources.items()},
    }
    # Leave the real WSe2 dataset as the active source.
    try:
        if hasattr(window, "activate_source"):
            window.activate_source(wse2_sid)
        elif hasattr(window.source_manager, "set_active"):
            window.source_manager.set_active(wse2_sid)
    except Exception:
        pass
    pump(app, None, until=lambda: bool(window._render_exact_ready and window.current_render_context),
         timeout=60)
    return ctx.sources


def make_config(ctx, window):
    from bandscope.agent.deepseek import MODEL
    from bandscope.ui.agent_config import AgentConfig
    config = AgentConfig(window.settings, store=ctx.provider_store,
                         sessions=ctx.sessions, skill_store=ctx.skills)
    config.reload()
    # Pre-populate the model-list cache so AgentDialog._load_models never starts a
    # network request for the offline acceptance run.
    for provider in list(getattr(config, "providers", ()) or ()):
        config.models.setdefault(provider.id, [MODEL])
    if getattr(config, "unsaved", None) is not None:
        config.models.setdefault(config.unsaved.id, [MODEL])
    window._agent_config = config
    return config


def setup_harness(ctx, *, make_dialog=True):
    from tests.support.agent import MemoryStore
    from bandscope.agent.credentials import Provider, ProviderStore
    from bandscope.agent.deepseek import ENDPOINT, MODEL
    from bandscope.agent.sessions import SessionStore
    from bandscope.agent.skills import SkillStore

    ctx.provider_store = MemoryStore()
    ctx.provider_store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL,
                                     "offline-scripted-only"))
    ctx.sessions = SessionStore(ctx.tmp_root / "agent" / "sessions")
    ctx.skills = SkillStore(ctx.tmp_root / "agent" / "skills")
    ctx.window = make_window(ctx)
    load_sources_into(ctx, ctx.window)
    ctx.config = make_config(ctx, ctx.window)
    ctx.transport = ScriptedTransport()
    if make_dialog:
        ctx.dialog, ctx.controller = make_agent(ctx.window, ctx.config, ctx.transport,
                                                app=ctx.app, skill_store=ctx.skills)
    ctx.host = None
    return ctx


def reopen_window(ctx):
    """Close the real main window and construct a fresh native window with the same stores."""
    if ctx.window is not None:
        safe_cleanup_window(ctx.window, ctx.app)
    ctx.window = None
    pump(ctx.app, None, seconds=0.25)
    ctx.transport = ScriptedTransport()
    ctx.window = make_window(ctx)
    load_sources_into(ctx, ctx.window)
    ctx.config = make_config(ctx, ctx.window)
    ctx.dialog, ctx.controller = make_agent(ctx.window, ctx.config, ctx.transport,
                                            app=ctx.app, skill_store=ctx.skills)
    ctx.host = None
    return ctx


def real_host(ctx):
    if ctx.host is None:
        ctx.host = ctx.window.project_host
    ctx.controller.project_host = ctx.host
    return ctx.host


def fresh_flow(ctx, *, policy=None, builtin=None, work_mode=None, sources=None):
    """Start from a clean blank session and deterministic UI selections."""
    dialog, controller, app = ctx.dialog, ctx.controller, ctx.app
    try:
        ctx.transport.clear()
        ctx.transport.gate = None
    except Exception:
        pass
    new_session(dialog, controller, app)
    if work_mode is not None:
        set_work_mode_ui(dialog, controller, work_mode, app)
    if builtin is not None:
        set_builtin_ui(dialog, controller, builtin, app)
    if policy is not None:
        set_policy_ui(dialog, controller, policy, app)
    if sources is not None:
        for sid in ctx.sources["all"]:
            toggle_source_ui(dialog, controller, sid, sid in sources, app)
    pump(app, dialog, seconds=0.05)
    return dialog, controller


def current_target(ctx):
    sid = ctx.window.source_manager.active_id
    pid = ctx.window.left_workspace.current_page_id
    return sid, pid


def latest_tool(controller, name):
    matches = entries_of(controller, kind="tool", name=name)
    return matches[-1] if matches else None


def last_notice_text(controller, code=None):
    items = notices(controller)
    if code is not None:
        items = [item for item in items if item.get("code") == code]
    return str(items[-1].get("text", "")) if items else ""


def last_message_text(controller):
    items = [entry for entry in current_entries(controller)
             if isinstance(entry, dict) and entry.get("kind") == "assistant"]
    return str(items[-1].get("text", "")) if items else ""


def choose_session_ui(ctx, session_id):
    from PyQt5.QtCore import Qt
    dialog, controller, app = ctx.dialog, ctx.controller, ctx.app
    row = None
    for index in range(dialog.sessions.count()):
        item = dialog.sessions.item(index)
        if item.data(Qt.UserRole) == session_id:
            row = index
            break
    if row is None:
        raise AssertionError("session row not found: " + str(session_id))
    dialog.sessions.setCurrentRow(row)
    app.processEvents()
    pump(app, dialog, seconds=0.15)
    return dialog.current is not None and dialog.current.id == session_id


def find_card_widget(dialog, kind=None, card_id=None):
    for cid, widget in dialog._card_widgets.items():
        if card_id is not None and cid != card_id:
            continue
        card = getattr(widget, "card", None)
        if kind is None or (isinstance(card, dict) and card.get("kind") == kind):
            return widget
    return None


def screenshot_report(ctx, scenario, name, widget, subdir="screenshots"):
    path = ctx.report.screenshot(scenario, name, widget, subdir=subdir)
    return path is not None


# --------------------------------------------------------------------------- A01
def scenario_a01(ctx):
    from PyQt5.QtCore import QPoint, QPointF, Qt
    from PyQt5.QtGui import QInputMethodEvent, QWheelEvent
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QActionGroup, QApplication
    from bandscope.agent.sessions import Session

    S = "A01"
    ctx.report.scenario(S, "New session, narrow window, themes, Chinese input, wheel lock, keyboard, menus, chips, slash, history")
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    window, transport = ctx.window, ctx.transport

    # Seed one user Skill and one long-name Skill to verify ordering, elision and wrapping.
    if not any(item.name == "EDC 积分" for item in ctx.skills.list()):
        ctx.skills.save("EDC 积分", "提取 EDC 并积分", "1. 检查能量轴与单位。\n2. 提取 EDC 并积分。")
    long_name = "超长名称的Skill用来检查省略和完整提示以及多个标签换行行为"
    if not any(item.name == long_name for item in ctx.skills.list()):
        ctx.skills.save(long_name, "长名称检查", "1. 检查标签换行。")
    fresh_flow(ctx, policy="auto", work_mode="analysis")

    # 1) left work-mode dropdown: single-select, two options, check on current.
    menu = dialog._work_menu()
    actions = menu.actions()
    expect(report, S, "work_mode_menu.two_options", [a.text() for a in actions] == ["处理分析", "插件制作"],
           str([a.text() for a in actions]))
    groups = menu.findChildren(QActionGroup)
    expect(report, S, "work_mode_menu.exclusive_single_select",
           all(a.isCheckable() for a in actions) and
           [a.isChecked() for a in actions] == [True, False] and
           bool(groups) and groups[0].isExclusive(),
           "checked=%r groups=%d" % ([a.isChecked() for a in actions], len(groups)))
    actions[1].trigger()
    pump(app, dialog, seconds=0.08)
    expect(report, S, "work_mode_menu.switches_and_checks_only_new",
           controller.snapshot().get("work_mode") == "authoring" and
           "插件制作" in dialog.work_bubble.text() and
           [a.isChecked() for a in dialog._work_menu().actions()] == [False, True],
           "bubble=%r snapshot=%r" % (dialog.work_bubble.text(), controller.snapshot().get("work_mode")))
    dialog._work_menu().actions()[0].trigger()
    pump(app, dialog, seconds=0.08)
    expect(report, S, "work_mode_menu.switch_back", controller.snapshot().get("work_mode") == "analysis",
           "mode=%r" % controller.snapshot().get("work_mode"))

    # 2) right data-source dropdown: multi-select and count.
    menu = dialog._source_menu()
    source_actions = [a for a in menu.actions() if a.text() and a.data() != "refresh"]
    refresh_actions = [a for a in menu.actions() if a.data() == "refresh"]
    expect(report, S, "source_menu.has_two_sources_and_refresh",
           len(source_actions) == 2 and len(refresh_actions) == 1 and
           refresh_actions[0].text() == "刷新列表" and
           all(a.isCheckable() for a in source_actions),
           "sources=%r actions=%r" % (len(source_actions), [a.text() for a in menu.actions() if a.text()]))
    source_actions[0].trigger()
    pump(app, dialog, seconds=0.08)
    source_actions[1].trigger()
    pump(app, dialog, seconds=0.08)
    expect(report, S, "source_menu.multi_select_count_grows",
           len(controller.snapshot().get("sources") or []) == 2 and "数据源 · 2" in dialog.source_bubble.text(),
           "bubble=%r" % dialog.source_bubble.text())
    menu = dialog._source_menu()
    action0 = next(a for a in menu.actions() if a.data() == source_actions[0].data())
    action0.setChecked(False)
    pump(app, dialog, seconds=0.08)
    expect(report, S, "source_menu.multi_select_count_shrinks",
           len(controller.snapshot().get("sources") or []) == 1 and "数据源 · 1" in dialog.source_bubble.text(),
           "bubble=%r sources=%r" % (dialog.source_bubble.text(), controller.snapshot().get("sources")))
    # leave both sources selected for later checks? reset to none so scenario is self-contained
    for sid in list(controller.snapshot().get("sources") or []):
        toggle_source_ui(dialog, controller, sid, False, app)

    # 3) 「＋」 only lists Skills: plan, goal, then user Skills.
    expected_skills = ["计划模式", "目标模式"] + [item.name for item in ctx.skills.list()]
    menu = dialog._skill_menu()
    texts = [a.text() for a in menu.actions()]
    forbidden = ("数据源", "保存为流程", "管理", "工程", "调试", "刷新")
    expect(report, S, "plus_menu.only_skills_in_order",
           texts == expected_skills and not any(w in text for text in texts for w in forbidden),
           "got=%r expected=%r" % (texts, expected_skills))
    expect(report, S, "plus_menu.builtins_checkable",
           all(a.isCheckable() for a in menu.actions()[:2]) and
           [a.data() for a in menu.actions()[:2]] == [("builtin", "plan"), ("builtin", "goal")],
           str([a.data() for a in menu.actions()[:2]]))

    # 4) chips: builtins exclusive, close, no duplicate, no empty row, wrap, no overlap.
    menu.actions()[0].trigger()  # plan
    pump(app, dialog, seconds=0.08)
    expect(report, S, "chips.builtin_plan_appears",
           list(dialog.chip_widgets) == [("builtin", "plan")] and not dialog.chips_row.isHidden(),
           str(list(dialog.chip_widgets)))
    dialog._skill_menu().actions()[1].trigger()  # goal replaces plan
    pump(app, dialog, seconds=0.08)
    expect(report, S, "chips.builtin_mutually_exclusive",
           list(dialog.chip_widgets) == [("builtin", "goal")], str(list(dialog.chip_widgets)))
    edc = next(item for item in ctx.skills.list() if item.name == "EDC 积分")
    long_item = next(item for item in ctx.skills.list() if item.name == long_name)
    dialog._toggle_skill(edc.id)
    pump(app, dialog, seconds=0.08)
    dialog._toggle_skill(edc.id)  # remove
    pump(app, dialog, seconds=0.08)
    dialog._toggle_skill(edc.id)  # add back; never duplicates
    pump(app, dialog, seconds=0.08)
    dialog._toggle_skill(long_item.id)
    pump(app, dialog, seconds=0.08)
    expect(report, S, "chips.no_duplicates_and_three_present",
           sorted(dialog.chip_widgets.keys()) == sorted([("builtin", "goal"), ("skill", edc.id),
                                                          ("skill", long_item.id)]) and
           dialog.chips_row.flow.count() == 3,
           "chips=%r flow_count=%d" % (list(dialog.chip_widgets), dialog.chips_row.flow.count()))
    dialog.resize(620, 640)
    pump(app, dialog, seconds=0.15)
    long_chip = dialog.chip_widgets[("skill", long_item.id)]
    flow = dialog.chips_row.flow
    narrow_height = flow.heightForWidth(150)
    wide_height = flow.heightForWidth(900)
    right_edge = dialog.go.mapTo(dialog, QPoint(dialog.go.width(), 0)).x()
    plus_left = dialog.plus.mapTo(dialog, QPoint(0, 0)).x()
    expect(report, S, "chips.wrap_elide_tooltip_and_no_overlap",
           narrow_height > wide_height and
           long_chip.label_widget.toolTip() == long_name and
           long_chip.label_widget.text().endswith("…") and
           dialog.prompt.isVisible() and dialog.go.isVisible() and dialog.plus.isVisible() and
           dialog.prompt.width() > 80 and dialog.go.width() > 0 and
           plus_left >= 0 and right_edge <= dialog.width(),
           "flow heights narrow=%s wide=%s prompt_w=%s go_right=%s width=%s" %
           (narrow_height, wide_height, dialog.prompt.width(), right_edge, dialog.width()))
    dialog.chip_widgets[("skill", long_item.id)].close_button.click()
    pump(app, dialog, seconds=0.08)
    expect(report, S, "chips.close_removes_only_target",
           ("skill", long_item.id) not in dialog.chip_widgets and
           len(dialog.chip_widgets) == 2 and not dialog.chips_row.isHidden(),
           str(list(dialog.chip_widgets)))
    dialog.chip_widgets[("skill", edc.id)].close_button.click()
    pump(app, dialog, seconds=0.08)
    dialog.chip_widgets[("builtin", "goal")].close_button.click()
    pump(app, dialog, seconds=0.08)
    expect(report, S, "chips.closing_all_leaves_no_empty_row",
           not dialog.chip_widgets and dialog.chips_row.isHidden() and
           dialog.composer.layout().count() == 2,
           "chips=%r hidden=%s layout=%d" % (list(dialog.chip_widgets), dialog.chips_row.isHidden(),
                                            dialog.composer.layout().count()))

    # 5) wheel over the three dropdowns must not change their values.
    def wheel_event():
        try:
            return QWheelEvent(QPointF(8, 8), QPointF(8, 8), QPoint(0, 0), QPoint(0, -120),
                               Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False)
        except TypeError:
            return QWheelEvent(QPoint(8, 8), QPoint(8, 8), QPoint(0, 0), QPoint(0, -120),
                               Qt.NoButton, Qt.NoModifier, False)

    before = [(c.currentIndex(), c.currentData()) for c in (dialog.model, dialog.effort, dialog.mode)]
    for combo in (dialog.model, dialog.effort, dialog.mode):
        QApplication.sendEvent(combo, wheel_event())
        line = combo.lineEdit() if hasattr(combo, "lineEdit") and combo.lineEdit() is not None else None
        if line is not None:
            QApplication.sendEvent(line, wheel_event())
        QApplication.sendEvent(combo.view().viewport(), wheel_event())
    app.processEvents()
    after = [(c.currentIndex(), c.currentData()) for c in (dialog.model, dialog.effort, dialog.mode)]
    expect(report, S, "wheel_over_dropdowns_does_not_change_values", before == after,
           "before=%r after=%r" % (before, after))

    # 6) Chinese IME commit, Shift+Enter newline.
    chinese = "比较两个口袋的时间演化"
    dialog.prompt.clear()
    app.processEvents()
    commit_event = QInputMethodEvent()
    commit_event.setCommitString(chinese)
    QApplication.sendEvent(dialog.prompt, commit_event)
    pump(app, dialog, seconds=0.08)
    expect(report, S, "chinese_input_commits_without_sending",
           dialog.prompt.toPlainText() == chinese and not dialog.prompt.is_composing() and
           transport.calls == 0,
           "text=%r calls=%d" % (dialog.prompt.toPlainText(), transport.calls))
    QTest.keyClick(dialog.prompt, Qt.Key_Return, Qt.ShiftModifier)
    pump(app, dialog, seconds=0.05)
    expect(report, S, "shift_enter_inserts_newline_without_send",
           "\n" in dialog.prompt.toPlainText() and transport.calls == 0,
           "text=%r calls=%d" % (dialog.prompt.toPlainText(), transport.calls))
    dialog.prompt.clear()
    app.processEvents()

    # 7) slash filtering with arrow keys, Enter replacement, Esc, IME composition guard.
    def set_prompt(text, cursor=None):
        dialog.prompt.setPlainText(text)
        cur = dialog.prompt.textCursor()
        cur.setPosition(len(text) if cursor is None else cursor)
        dialog.prompt.setTextCursor(cur)
        app.processEvents()

    set_prompt("/")
    pump(app, dialog, seconds=0.05)
    suggest_items = [dialog.suggest.item(i).text() for i in range(dialog.suggest.count())]
    expect(report, S, "slash_menu_lists_all_skills_in_order",
           not dialog.suggest.isHidden() and suggest_items == expected_skills and
           dialog.suggest.currentRow() == 0,
           "items=%r hidden=%s row=%d" % (suggest_items, dialog.suggest.isHidden(),
                                         dialog.suggest.currentRow()))
    QTest.keyClick(dialog.prompt, Qt.Key_Down)
    app.processEvents()
    down_row = dialog.suggest.currentRow()
    QTest.keyClick(dialog.prompt, Qt.Key_Up)
    app.processEvents()
    up_row = dialog.suggest.currentRow()
    QTest.keyClick(dialog.prompt, Qt.Key_Escape)
    app.processEvents()
    expect(report, S, "slash_arrow_keys_and_escape",
           down_row == 1 and up_row == 0 and dialog.suggest.isHidden() and transport.calls == 0,
           "down=%d up=%d hidden=%s calls=%d" % (down_row, up_row, dialog.suggest.isHidden(),
                                                transport.calls))
    set_prompt("帮我 /e 分析", cursor=len("帮我 /e"))
    pump(app, dialog, seconds=0.05)
    filtered = [dialog.suggest.item(i).text() for i in range(dialog.suggest.count())]
    QTest.keyClick(dialog.prompt, Qt.Key_Return)
    pump(app, dialog, seconds=0.08)
    expect(report, S, "slash_filter_enter_replaces_fragment_and_adds_chip",
           filtered == ["EDC 积分"] and dialog.prompt.toPlainText() == "帮我 /EDC 积分 分析" and
           ("skill", edc.id) in dialog.chip_widgets and transport.calls == 0,
           "filtered=%r prompt=%r chips=%r" % (filtered, dialog.prompt.toPlainText(),
                                               list(dialog.chip_widgets)))
    # IME composition does not open candidates or send.
    set_prompt("")
    QApplication.sendEvent(dialog.prompt, QInputMethodEvent("/", []))
    app.processEvents()
    expect(report, S, "slash_ime_composition_does_not_open_candidates",
           dialog.prompt.is_composing() and dialog.suggest.isHidden(), "")
    QApplication.sendEvent(dialog.prompt, QInputMethodEvent("", []))
    app.processEvents()
    # Enter sends a normal message.
    transport.push(answer("收到中文消息"))
    set_prompt("你好")
    QTest.keyClick(dialog.prompt, Qt.Key_Return)
    ok = wait_until(app, dialog, lambda: transport.calls >= 1 and
                    not controller.snapshot().get("running") and
                    controller.snapshot().get("state") == "done", timeout=15)
    expect(report, S, "keyboard_enter_sends_and_clears_input",
           ok and dialog.prompt.toPlainText() == "" and
           any(e.get("kind") == "user" and e.get("text") == "你好" for e in current_entries(controller)),
           "calls=%d state=%r prompt=%r" % (transport.calls, controller.snapshot().get("state"),
                                            dialog.prompt.toPlainText()))

    # 8) themes light/dark on the narrow dialog with chips visible; screenshots.
    dialog._choose_builtin("plan")
    dialog._toggle_skill(edc.id)
    pump(app, dialog, seconds=0.1)
    dialog.resize(620, 640)
    window._set_theme("light")
    pump(app, dialog, seconds=0.12)
    shot_light = screenshot_report(ctx, S, "a01_light_narrow.png", dialog)
    window._set_theme("dark")
    pump(app, dialog, seconds=0.12)
    shot_dark = screenshot_report(ctx, S, "a01_dark_narrow.png", dialog)
    expect(report, S, "themes_light_and_dark_screenshots", shot_light and shot_dark,
           "light=%s dark=%s" % (shot_light, shot_dark))
    window._set_theme("light")
    dialog.resize(1100, 760)
    pump(app, dialog, seconds=0.1)

    # 9) an older conversation opens.
    old = Session(title="旧对话-色带核对")
    old.entries.extend([
        {"kind": "user", "text": "把色带改成 inferno", "time": 1.0, "turn": 0},
        {"kind": "assistant", "text": "已改为 inferno。", "time": 2.0, "turn": 0},
    ])
    ctx.sessions.save(old)
    dialog._reload_sessions()
    pump(app, dialog, seconds=0.1)
    opened = choose_session_ui(ctx, old.id)
    body_texts = [e.get("text") for e in (dialog.current.entries if dialog.current else []) if isinstance(e, dict)]
    expect(report, S, "older_conversation_opens_with_entries",
           opened and controller.snapshot().get("session_id") == old.id and
           "把色带改成 inferno" in body_texts and "已改为 inferno。" in body_texts,
           "opened=%s session=%r entries=%r" % (opened, controller.snapshot().get("session_id"),
                                                body_texts))
    screenshot_report(ctx, S, "a01_older_conversation.png", dialog)


# --------------------------------------------------------------------------- Cards
def proposal_reply(controller, name, summary, body):
    def make(_body):
        source_id = ""
        try:
            messages = controller._user_messages()
            if messages:
                source_id = str(messages[-1].get("id") or "")
        except Exception:
            source_id = ""
        if not source_id:
            for entry in reversed(current_entries(controller)):
                if isinstance(entry, dict) and entry.get("kind") == "user":
                    source_id = str(getattr(controller, "_user_message_id", lambda _e: _e.get("id") or "")(entry) or "")
                    if source_id:
                        break
        return tool_reply("propose_skill", {
            "source_message_id": source_id,
            "name": name,
            "summary": summary,
            "body": body,
        })
    return make

def run_skill_save_probe(args):
    """Child-process probe: click the real Skill preview 保存 button and report survival."""
    sandbox, _verdict = isolate_for_script(args)
    from PyQt5.QtWidgets import QApplication
    from bandscope.ui.agent_config import AgentConfig
    from bandscope.agent.credentials import Provider, ProviderStore
    from bandscope.agent.deepseek import ENDPOINT, MODEL
    from bandscope.agent.sessions import SessionStore
    from bandscope.agent.skills import SkillStore
    from tests.support.agent import MemoryStore

    app = QApplication.instance() or QApplication([])
    ctx = SimpleNamespace(args=args, app=app, tmp_root=sandbox, sources={})
    store = MemoryStore()
    store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "offline-probe"))
    config = AgentConfig(None, store=store, sessions=SessionStore(sandbox / "agent" / "sessions"),
                         skill_store=SkillStore(sandbox / "agent" / "skills"))
    window = make_window(ctx)
    window._agent_config = config
    transport = ScriptedTransport()
    dialog, controller = make_agent(window, config, transport, app=app, skill_store=config.skill_store)
    transport.push(proposal_reply(controller, "探针 Skill", "简介", "1. 步骤。"))
    transport.push(answer("ok"))
    dialog.prompt.setPlainText("把刚才的流程保存为 Skill")
    dialog.start()
    ok = wait_until(app, dialog, lambda: latest_card_from_dialog(dialog, "skill_preview", "open") is not None,
                    timeout=10)
    if not ok:
        print("PROBE_NO_CARD", flush=True)
        return 2
    card = latest_card_from_dialog(dialog, "skill_preview", "open")
    widget = card_widget(dialog, card["id"])
    print("PROBE_CLICKING_SAVE", flush=True)
    widget.save_button.click()
    print("PROBE_SURVIVED", [e.name for e in config.skill_store.list()], flush=True)
    return 0


QUESTION_ARGS = {
    "questions": [{
        "id": "which",
        "prompt": "比较两个口袋时，希望看哪一种变化？",
        "context": "两个选区面积不同，平均值更适合比较局部亮度。",
        "selection": "single",
        "options": [
            {"id": "avg", "label": "每个有效采样点的平均强度",
             "reason": "平均值更适合比较局部亮度。", "recommended": True},
            {"id": "sum", "label": "选区总强度",
             "reason": "保留选区面积对总信号的贡献。", "recommended": False},
        ],
        "allow_text": True,
        "unit": "meV",
    }]
}

PLAN_ARGS = {
    "goal": "比较两个口袋的时间演化",
    "deliverables": ["时间演化曲线", "导出 CSV"],
    "scope": "两个选区的 EDC",
    "excluded": ["不做三维拟合"],
    "choices": ["按面积归一化"],
    "assumptions": ["能量轴为索引"],
    "steps": [
        {"id": "s1", "text": "读取源与选区", "milestone": False},
        {"id": "s2", "text": "导出曲线并核对", "milestone": True},
    ],
    "changes": ["新建结果页"],
    "verification": "重读结果页轴与点数",
}

PLAN_ARGS_V2 = dict(PLAN_ARGS, steps=[
    {"id": "s1", "text": "先检查能窗", "milestone": True},
    {"id": "s2", "text": "计算曲线并导出", "milestone": True},
])

PATH_QUESTION_ARGS = {
    "questions": [{
        "id": "path",
        "prompt": "现有工具不足以完成这次拟合，请选择接下来怎么做",
        "context": "现有内置工具和已加载插件都没有直接拟合入口。",
        "selection": "single",
        "options": [
            {"id": "switch_to_authoring", "label": "切到插件制作",
             "reason": "把做法做成可重复使用的插件", "recommended": True},
            {"id": "oneshot_code", "label": "写一次性代码验证并返回结果",
             "reason": "留在处理分析，用受限数值计算返回结果", "recommended": False},
            {"id": "manual_input", "label": "自己填写做法",
             "reason": "写下新的做法、简化范围或放弃本步", "recommended": False},
        ],
        "allow_text": True,
    }]
}


def scenario_cards(ctx):
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest

    S = "Cards"
    ctx.report.scenario(S, "Question, plan, goal, permission, plugin, Skill preview and path choice cards in the real window")
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    sid, pid = current_target(ctx)

    # --- question card ---
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    calls_q0 = transport.calls
    transport.push(tool_reply("ask_user", QUESTION_ARGS))
    transport.push(answer("按照你的选择继续。"))
    send_text(dialog, controller, "比较两个口袋时，希望看哪一种变化？", app)
    qcard, qwidget = wait_card(app, dialog, controller, "question", "open")
    labels = text_of_labels(qwidget)
    option_widgets = qwidget.option_widgets.get("which", {})
    q_ok = run_checks(report, S, [
        ("question.recommended_reason_unit_and_free_text",
         "推荐" in labels and
         any("平均值更适合比较局部亮度" in text for text in labels) and
         any("单位：meV" in text for text in labels) and
         qwidget.text_edits["which"].placeholderText() == "填写数值或要求（meV）" and
         button_texts(qwidget) == ["取消", "提交回答"],
         "labels=%r" % labels),
        ("question.recommended_not_preselected",
         not any(widget.isChecked() for widget in option_widgets.values()),
         "checked=%r" % {k: v.isChecked() for k, v in option_widgets.items()}),
    ])
    screenshot_report(ctx, S, "cards_question.png", qwidget)
    qwidget.submit_button.click()
    app.processEvents()
    empty_blocked = (not qwidget.error.isHidden() and qwidget.error.text() != "" and
                     transport.calls - calls_q0 == 1)
    radio = option_widgets["sum"]
    radio.setFocus()
    QTest.keyClick(radio, Qt.Key_Space)
    app.processEvents()
    qwidget.text_edits["which"].setText("比较 10 meV 窗口")
    qwidget.submit_button.setFocus()
    QTest.keyClick(qwidget.submit_button, Qt.Key_Space)
    done = wait_until(app, dialog,
                      lambda: transport.calls - calls_q0 >= 2 and controller.snapshot().get("state") == "done",
                      timeout=15)
    answered_card = latest_card_from_dialog(dialog, "question")
    collapsed_labels = text_of_labels(card_widget(dialog, qcard["id"])) if card_widget(dialog, qcard["id"]) else []
    run_checks(report, S, [
        ("question.empty_submit_blocked", empty_blocked, "calls_delta=%d" % (transport.calls - calls_q0)),
        ("question.keyboard_select_free_text_and_submit",
         done and answered_card and answered_card.get("status") == "answered" and
         any("选区总强度" in text and "答：" in text for text in collapsed_labels) and
         any("比较 10 meV 窗口" in text for text in collapsed_labels),
         "status=%r labels=%r" % (answered_card.get("status") if answered_card else None, collapsed_labels)),
    ])
    tool_receipt = latest_tool(controller, "ask_user")
    answer_receipt = (tool_receipt or {}).get("result", {})
    expect(report, S, "question.tool_receipt_has_structured_answer",
           isinstance(answer_receipt, dict) and answer_receipt.get("ok") and
           answer_receipt.get("answers", {}).get("which", {}).get("selected") == ["sum"],
           str(answer_receipt)[:240])
    # question cancel
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    transport.push(tool_reply("ask_user", QUESTION_ARGS))
    transport.push(answer("已取消"))
    send_text(dialog, controller, "再问一次", app)
    qcard2, qwidget2 = wait_card(app, dialog, controller, "question", "open")
    qwidget2.cancel_button.click()
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("paused", "done"), timeout=10)
    cancelled = latest_card_from_dialog(dialog, "question")
    expect(report, S, "question.cancel_collapses_and_pauses",
           cancelled and cancelled.get("status") == "cancelled" and
           controller.snapshot().get("state") == "paused" and
           any("已取消" in text for text in text_of_labels(card_widget(dialog, qcard2["id"]))),
           "status=%r state=%r" % (cancelled.get("status") if cancelled else None,
                                   controller.snapshot().get("state")))
    # cancel leaves task paused -> stop it for the next flow
    controller.stop()
    pump(app, dialog, seconds=0.05)

    # --- plan card ---
    dialog, controller = fresh_flow(ctx, policy="auto", builtin="plan", work_mode="analysis", sources=[sid])
    transport.push(tool_reply("present_plan", PLAN_ARGS))
    send_text(dialog, controller, "比较两个口袋的时间演化", app)
    pcard, pwidget = wait_card(app, dialog, controller, "plan", "draft")
    plan_labels = text_of_labels(pwidget)
    joined = "\n".join(plan_labels)
    needed = ("比较两个口袋的时间演化", "时间演化曲线", "导出 CSV", "两个选区的 EDC",
              "不做三维拟合", "按面积归一化", "能量轴为索引", "新建结果页", "重读结果页轴与点数",
              "里程碑", "v1", "待确认")
    run_checks(report, S, [
        ("plan.renders_all_sections_and_actions",
         all(item in joined for item in needed) and
         button_texts(pwidget) == ["执行计划", "转为目标执行", "继续修改", "退出计划"],
         "buttons=%r" % button_texts(pwidget)),
        ("plan.recommended_no_buttons_auto_pressed",
         controller.snapshot().get("state") == "waiting_plan" and
         not controller.snapshot().get("running") or
         controller.snapshot().get("state") == "waiting_plan",
         "state=%r" % controller.snapshot().get("state")),
    ])
    screenshot_report(ctx, S, "cards_plan.png", pwidget)
    pwidget.execute_button.setFocus()
    pwidget.revise_button.click()
    pump(app, dialog, seconds=0.08)
    expect(report, S, "plan.revise_keeps_waiting_and_notifies",
           controller.snapshot().get("state") == "waiting_plan" and
           last_notice_text(controller, "plan_revise") != "",
           "state=%r notice=%r" % (controller.snapshot().get("state"),
                                   last_notice_text(controller, "plan_revise")))
    transport.push(tool_reply("present_plan", PLAN_ARGS_V2))
    send_text(dialog, controller, "把步骤改成先检查能窗", app)
    ok = wait_until(app, dialog,
                    lambda: (latest_card_from_dialog(dialog, "plan", "draft") or {}).get("version") == 2,
                    timeout=15)
    new_card = latest_card_from_dialog(dialog, "plan", "draft")
    old_widget = card_widget(dialog, pcard["id"])
    new_widget = card_widget(dialog, new_card["id"]) if new_card else None
    old_disabled = old_widget is not None and all(not b.isEnabled() for b in old_widget.buttons.values())
    new_enabled = new_widget is not None and all(b.isEnabled() for b in new_widget.buttons.values())
    expect(report, S, "plan.edit_invalidates_old_card_and_enables_new",
           ok and old_disabled and new_enabled and
           (new_card.get("version") == 2) and
           any("先检查能窗" in text for text in text_of_labels(new_widget)),
           "ok=%s old_disabled=%s new_enabled=%s version=%r" %
           (ok, old_disabled, new_enabled, new_card.get("version") if new_card else None))
    screenshot_report(ctx, S, "cards_plan_revised.png", dialog)
    new_widget.exit_button.click()
    pump(app, dialog, seconds=0.1)
    expect(report, S, "plan.exit_stops_and_clears_builtin",
           controller.snapshot().get("state") == "stopped" and
           controller.snapshot().get("builtin") is None and
           ("builtin", "plan") not in dialog.chip_widgets,
           "state=%r builtin=%r" % (controller.snapshot().get("state"),
                                    controller.snapshot().get("builtin")))

    # --- goal card ---
    dialog, controller = fresh_flow(ctx, policy="always", builtin="goal", work_mode="analysis", sources=[sid])
    goal_question = {
        "questions": [{
            "id": "export_ready",
            "prompt": "导出目录已经设置好了吗？",
            "context": "需要确认导出位置后再继续。",
            "selection": "single",
            "options": [
                {"id": "yes", "label": "已设置", "reason": "可以继续导出。", "recommended": True},
                {"id": "no", "label": "还没设置", "reason": "先暂停导出。", "recommended": False},
            ],
            "allow_text": False,
        }]
    }

    def goal_update_reply(_body):
        rec = latest_tool(controller, "describe_page")
        result = (rec or {}).get("result") or {}
        frames = result.get("frame_indices") or []
        values = [int(x) for x in frames
                  if isinstance(x, (int, float)) and not isinstance(x, bool)]
        # describe_page reports frame_indices as an inclusive [low, high] pair.
        if len(values) == 2:
            count = max(0, max(values) - min(values) + 1)
        else:
            count = len(values)
        return tool_reply("update_goal", {
            "criteria": [
                {"id": "c1", "text": "确认当前页面帧数", "state": "passed",
                 "evidence": "frame_count=%d" % count},
                {"id": "c2", "text": "导出核对结果", "state": "pending"},
            ],
            "status": "continue", "reason": "已读取页面，继续导出",
        })

    transport.push(tool_reply("ask_user", goal_question))
    transport.push(tool_reply("describe_page", {"source_id": sid, "page_id": pid}))
    transport.push(goal_update_reply)
    transport.push(answer("第一段总结"))
    send_text(dialog, controller, "核对当前页面的帧数并导出", app)
    gq_card, gq_widget = wait_card(app, dialog, controller, "question", "open")
    gcard = latest_card_from_dialog(dialog, "goal")
    gwidget = card_widget(dialog, gcard["id"]) if gcard else None
    waiting_user_text = gwidget.waiting_label.text() if gwidget is not None else ""
    gq_widget.option_widgets["export_ready"]["yes"].setChecked(True)
    gq_widget.submit_button.click()
    wait_until(app, dialog,
               lambda: latest_tool(controller, "update_goal") is not None or
               controller.snapshot().get("state") in ("paused", "done"), timeout=20)
    pump(app, dialog, seconds=0.2)
    try:
        controller.pause()
    except Exception:
        pass
    pump(app, dialog, seconds=0.2)
    gcard = latest_card_from_dialog(dialog, "goal")
    gwidget = card_widget(dialog, gcard["id"]) if gcard else None
    waiting_text = ""
    if gwidget is not None:
        labels_now = text_of_labels(gwidget)
        waiting_text = gwidget.waiting_label.text()
        row_kinds = {row["id"]: row["kind"] for row in gwidget.criteria_rows}
        criterion_labels = ("\n".join(text_of_labels(gwidget.criteria_rows[0]["widget"]))
                            if gwidget.criteria_rows else "")
        goal_ok = (any("已验收 1/2" in text for text in labels_now) and
                   row_kinds.get("c1") == "accepted" and
                   "frame_count=" in criterion_labels and
                   any(ch.isdigit() for ch in gwidget.usage_label.text()) and
                   waiting_user_text == "等待你处理")
        report.check(S, "goal.criteria_evidence_usage_waiting_kind", goal_ok,
                     "labels=%r waiting_user=%r waiting_now=%r usage=%r criteria=%r evidence=%r" %
                     ([t for t in labels_now if "验收" in t or "待" in t][:4], waiting_user_text,
                      waiting_text, gwidget.usage_label.text(), row_kinds, criterion_labels))
        screenshot_report(ctx, S, "cards_goal.png", gwidget)
    else:
        report.check(S, "goal.criteria_evidence_usage_waiting_kind", False,
                     "goal card widget missing; state=%r" % controller.snapshot().get("state"))
    try:
        controller.stop()
        pump(app, dialog, seconds=0.05)
    except Exception:
        pass

    # --- permission cards (real project write so allow/auto-release actually execute once) ---
    host = real_host(ctx)
    perm_pid = "cards_perm_demo"
    try:
        host.store.get(perm_pid)
    except Exception:
        host.store.create(perm_pid, name="权限演示", description="用于权限卡片验收",
                          version="1.0.0")
    readme_baseline = host.store.digest(perm_pid, "README.md")

    def bind_perm_project(dialog, controller, policy):
        dialog, controller = fresh_flow(ctx, policy=policy, builtin=None,
                                        work_mode="authoring", sources=[])
        controller.set_project(perm_pid)
        pump(app, dialog, seconds=0.08)
        return dialog, controller

    def write_readme_reply(request_id, content):
        baseline = host.store.digest(perm_pid, "README.md")
        return tool_reply("write_project_file", {
            "project_id": perm_pid, "path": "README.md", "content": content,
            "baseline": baseline, "request_id": request_id})

    # allow + details fold + keyboard approve
    dialog, controller = bind_perm_project(dialog, controller, "ask")
    before_revs = len(host.store.revisions(perm_pid))
    transport.push(write_readme_reply("cards-perm-1", "权限允许后写入一次\n"))
    transport.push(answer("权限已允许并写入。"))
    send_text(dialog, controller, "更新权限演示工程的说明文件", app)
    perm, perm_widget = wait_card(app, dialog, controller, "permission", "open")
    labels = text_of_labels(perm_widget)
    perm_buttons = button_texts(perm_widget)
    details_hidden = perm_widget.details_body.isHidden() if perm_widget.details_body else None
    perm_widget.details_toggle.setFocus()
    QTest.keyClick(perm_widget.details_toggle, Qt.Key_Space)
    app.processEvents()
    details_shown = (perm_widget.details_body is not None and
                     not perm_widget.details_body.isHidden() and
                     "README.md" in perm_widget.details_body.toPlainText() and
                     "baseline" in perm_widget.details_body.toPlainText())
    screenshot_report(ctx, S, "cards_permission.png", perm_widget)
    perm_widget.allow_button.setFocus()
    QTest.keyClick(perm_widget.allow_button, Qt.Key_Space)
    done = wait_until(app, dialog,
                      lambda: transport.calls >= 2 and controller.snapshot().get("state") == "done",
                      timeout=15)
    final_perm = latest_card_from_dialog(dialog, "permission")
    after_revs = len(host.store.revisions(perm_pid))
    run_checks(report, S, [
        ("permission.allow_deny_details_fold",
         # The permission card fold button is labelled 「记录」 in the current UI
         # (previously 「详情」); the fold behaviour and fields are unchanged.
         perm_buttons == ["记录", "允许", "拒绝"] and details_hidden and details_shown and
         any("修改插件工程文件" in text for text in labels) and
         any("工程 " + perm_pid in text for text in labels) and
         any("影响：" in text and "README.md" in text for text in labels),
         "buttons=%r hidden=%s shown=%s labels=%r" %
         (perm_buttons, details_hidden, details_shown, labels[:8])),
        ("permission.keyboard_approve_records_once",
         done and final_perm and final_perm.get("status") == "approved" and
         after_revs == before_revs + 1,
         "done=%s status=%r state=%r revisions=%d->%d" %
         (done, final_perm.get("status") if final_perm else None,
          controller.snapshot().get("state"), before_revs, after_revs)),
    ])
    # forced badge + stays open across level changes + deny
    dialog, controller = fresh_flow(ctx, policy="always", builtin=None, work_mode="analysis", sources=[sid])
    transport.push(tool_reply("commit_result", {
        "source_id": sid, "page_id": pid, "revision": "0" * 24, "result_id": "rid-demo",
        "artifact": "slice_dos", "criterion": "固定范围复核", "request_id": "cards-commit-1"}))
    send_text(dialog, controller, "提交科研结果", app)
    forced, forced_widget = wait_card(app, dialog, controller, "permission", "open")
    forced_label = forced_widget.forced_label.text() if forced_widget.forced_label else ""
    screenshot_report(ctx, S, "cards_permission_forced.png", forced_widget)
    set_policy_ui(dialog, controller, "auto", app)
    still_auto = latest_card_from_dialog(dialog, "permission")
    set_policy_ui(dialog, controller, "ask", app)
    still_ask = latest_card_from_dialog(dialog, "permission")
    set_policy_ui(dialog, controller, "always", app)
    still_always = latest_card_from_dialog(dialog, "permission")
    forced_widget.deny_button.click()
    wait_until(app, dialog, lambda: controller.snapshot().get("state") == "stopped", timeout=10)
    declined = latest_card_from_dialog(dialog, "permission")
    run_checks(report, S, [
        ("permission.forced_badge_and_never_auto_released",
         forced.get("forced") is True and "强制确认" in forced_label and
         "不能自动放行" in forced_label and
         all(card and card.get("status") == "open" and card.get("id") == forced["id"]
             for card in (still_auto, still_ask, still_always)),
         "forced=%r label=%r statuses=%r" %
         (forced.get("forced"), forced_label,
          [c.get("status") if c else None for c in (still_auto, still_ask, still_always)])),
        ("permission.deny_stops_without_execution",
         declined and declined.get("status") == "declined" and
         controller.snapshot().get("state") == "stopped",
         "status=%r state=%r" % (declined.get("status") if declined else None,
                                 controller.snapshot().get("state"))),
    ])
    # level raise auto-releases a releasable card with 「按新授权继续」 once
    dialog, controller = bind_perm_project(dialog, controller, "ask")
    before_auto_revs = len(host.store.revisions(perm_pid))
    transport.push(write_readme_reply("cards-perm-auto", "新授权自动写入一次\n"))
    transport.push(answer("已按新授权完成写入。"))
    send_text(dialog, controller, "再更新一次说明文件", app)
    pending, pending_widget = wait_card(app, dialog, controller, "permission", "open")
    before_auto_content = host.store.read(perm_pid, "README.md")
    set_policy_ui(dialog, controller, "always", app)
    wait_until(app, dialog, lambda: transport.calls >= 2 and
               controller.snapshot().get("state") == "done", timeout=15)
    auto_card = latest_card_from_dialog(dialog, "permission")
    auto_widget = card_widget(dialog, pending["id"])
    auto_labels = text_of_labels(auto_widget) if auto_widget else []
    after_auto_revs = len(host.store.revisions(perm_pid))
    after_auto_content = host.store.read(perm_pid, "README.md")
    expect(report, S, "permission.raise_level_continues_once_with_note",
           auto_card and auto_card.get("status") == "auto" and
           auto_card.get("note") == "按新授权继续" and
           any("按新授权继续" in text for text in auto_labels) and
           before_auto_content != after_auto_content and
           after_auto_revs == before_auto_revs + 1 and
           controller.snapshot().get("state") == "done",
           "status=%r note=%r labels=%r revs=%d->%d state=%r" %
           (auto_card.get("status") if auto_card else None,
            auto_card.get("note") if auto_card else None, auto_labels,
            before_auto_revs, after_auto_revs, controller.snapshot().get("state")))
    screenshot_report(ctx, S, "cards_permission_auto.png", auto_widget if auto_widget else dialog)

    # --- path choice card ---
    dialog, controller = fresh_flow(ctx, policy="always", builtin=None, work_mode="analysis", sources=[sid])
    had_hook = hasattr(controller, "_oneshot_available_fn")
    old_hook = getattr(controller, "_oneshot_available_fn", None)
    availability_note = "real_environment"
    try:
        if controller._oneshot_available():
            controller._oneshot_available_fn = lambda: False
            availability_note = "availability_hook_false_for_disabled_reason"
        transport.push(tool_reply("ask_user", PATH_QUESTION_ARGS))
        transport.push(answer("按你填写的新做法执行"))
        send_text(dialog, controller, "对这条曲线做拟合", app)
        ccard, cwidget = wait_card(app, dialog, controller, "choice", "open")
        labels = text_of_labels(cwidget)
        option_widgets = cwidget.option_widgets
        disabled_ok = False
        if "oneshot_code" in option_widgets:
            disabled_ok = (not option_widgets["oneshot_code"].isEnabled() and
                           any("不可用：" in text for text in labels))
        screenshot_report(ctx, S, "cards_choice.png", cwidget)
        choice_buttons = button_texts(cwidget)
        no_preselect = not any(w.isChecked() for w in option_widgets.values())
        cwidget.text_edit.setText("先只做线性拟合")
        cwidget.confirm_button.click()
        wait_until(app, dialog, lambda: transport.calls >= 2 and
                   controller.snapshot().get("state") == "done", timeout=15)
        resolved = latest_card_from_dialog(dialog, "choice")
        run_checks(report, S, [
            ("choice.recommended_disabled_reason_free_text",
             "推荐" in labels and disabled_ok and no_preselect and
             cwidget.text_edit is not None and
             choice_buttons == ["取消", "确认选择"] and
             ccard.get("prompt", "") != "",
             "labels=%r disabled_ok=%s availability=%s buttons=%r" %
             (labels, disabled_ok, availability_note, choice_buttons)),
            ("choice.free_text_resolves_and_never_auto_submits",
             resolved and resolved.get("status") == "resolved" and
             controller.snapshot().get("state") == "done" and
             any("先只做线性拟合" in str(item) for item in (controller.task.constraints if controller.task else [])),
             "status=%r state=%r constraints=%r" %
             (resolved.get("status") if resolved else None,
              controller.snapshot().get("state"),
              controller.task.constraints if controller.task else None)),
        ])
    finally:
        if had_hook:
            controller._oneshot_available_fn = old_hook
        elif hasattr(controller, "_oneshot_available_fn"):
            try:
                del controller._oneshot_available_fn
            except Exception:
                pass

    report.scenario(S, "Question, plan, goal, permission, plugin, Skill preview and path choice cards in the real window")


# --------------------------------------------------------------------------- A03
def scenario_a03(ctx):
    S = "A03"
    ctx.report.scenario(S, "Plan mode read-only at always; page/control/export/project-write/hot-load blocked; plan revision, execute and to-goal")
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    sid, pid = current_target(ctx)

    # 1) Analysis plan mode at always: page creation, control operation, export are blocked.
    dialog, controller = fresh_flow(ctx, policy="always", builtin="plan", work_mode="analysis", sources=[sid])
    export_dir = ctx.tmp_root / "a03_export"
    export_dir.mkdir(parents=True, exist_ok=True)
    controller.set_directory(str(export_dir))
    pump(app, dialog, seconds=0.08)
    source = window.source_manager.get(sid)
    pages_before = list(getattr(source, "page_ids", ()))
    views_before = list(window.left_workspace.view_order)
    result_pages_before = len(getattr(window.left_workspace, "page_specs", {}) or {})
    transport.push(batch_reply(
        ("create_result", {"source_id": sid, "page_id": pid, "action": "slice_xy",
                           "request_id": "a03-page-1"}),
        ("operate_control", {"source_id": sid, "page_id": pid, "revision": "0" * 24,
                             "control_id": "tool-btn", "value": "true",
                             "request_id": "a03-ctrl-1"}),
        ("export_1d", {"source_id": sid, "page_id": pid, "revision": "0" * 24,
                       "request_id": "a03-export-1", "kind": "data", "fmt": "csv",
                       "filename": "plan_blocked.csv"})))
    transport.push(answer("计划阶段只讨论，不执行这些操作。"))
    bodies_before = len(transport.bodies)
    send_text(dialog, controller, "比较两个口袋的时间演化", app)
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("paused", "done"), timeout=20)
    pump(app, dialog, seconds=0.1)
    analysis_bodies = transport.bodies[bodies_before:]
    offered = set()
    if analysis_bodies:
        offered = {t.get("function", {}).get("name") for t in analysis_bodies[0].get("tools", [])}
    pages_after = list(getattr(source, "page_ids", ()))
    result_pages_after = len(getattr(window.left_workspace, "page_specs", {}) or {})
    exported = list(export_dir.iterdir())
    refused_notices = [n for n in notices(controller)
                       if "unknown_tool" in str(n.get("code") or "") or
                       "不允许" in str(n.get("text") or "") or
                       "模型请求未完成" in str(n.get("text") or "")]
    run_checks(report, S, [
        ("analysis_plan_toolset_read_only_at_always",
         not ({"create_result", "operate_control", "export_1d", "write_project_file",
               "load_project", "reload_project"} & offered) and
         {"ask_user", "present_plan", "get_workspace", "describe_page"} <= offered,
         "offered=%r" % sorted(offered)),
        ("analysis_plan_blocks_page_control_export_without_side_effects",
         bool(refused_notices) and
         pages_after == pages_before and result_pages_after == result_pages_before and
         list(window.left_workspace.view_order) == views_before and not exported,
         "attempted=create_result,operate_control,export_1d notices=%r pages=%r->%r "
         "result_pages=%d->%d exported=%r state=%r" %
         ([(n.get("code"), n.get("text")) for n in refused_notices][-2:],
          pages_before, pages_after, result_pages_before, result_pages_after,
          [p.name for p in exported], controller.snapshot().get("state"))),
    ])
    screenshot_report(ctx, S, "a03_plan_analysis_blocked.png", dialog)

    # 2) Authoring plan mode at always: project write, hot-load, synthetic test are blocked.
    host = real_host(ctx)
    guard_pid = "a03_plan_guard"
    try:
        host.store.get(guard_pid)
    except Exception:
        host.store.create(guard_pid, name="计划守卫演示", description="A03 guard", version="1.0.0")
    digest_before = host.store.digest(guard_pid)
    entry_baseline = host.store.digest(guard_pid, "entry.py")
    dialog, controller = fresh_flow(ctx, policy="always", builtin="plan", work_mode="authoring", sources=[])
    controller.set_project(guard_pid)
    pump(app, dialog, seconds=0.08)
    transport.push(batch_reply(
        ("write_project_file", {"project_id": guard_pid, "path": "entry.py",
                                "content": "# plan must not write\n", "baseline": entry_baseline,
                                "request_id": "a03-write-1"}),
        ("load_project", {"project_id": guard_pid, "request_id": "a03-load-1"}),
        ("test_project", {"project_id": guard_pid, "request_id": "a03-test-1"})))
    transport.push(answer("计划阶段保持工程只读。"))
    bodies_before = len(transport.bodies)
    send_text(dialog, controller, "把刚才的分析做成插件", app)
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("paused", "done"), timeout=20)
    pump(app, dialog, seconds=0.1)
    author_bodies = transport.bodies[bodies_before:]
    author_offered = set()
    if author_bodies:
        body = author_bodies[0]
        author_offered = {t.get("function", {}).get("name") for t in body.get("tools", [])}
    trial_status = host._trial_status(guard_pid)
    author_refused = [n for n in notices(controller)
                      if "unknown_tool" in str(n.get("code") or "") or
                      "模型请求未完成" in str(n.get("text") or "")]
    run_checks(report, S, [
        ("authoring_plan_toolset_read_only_at_always",
         not ({"write_project_file", "delete_project_file", "test_project", "load_project",
               "reload_project"} & author_offered) and
         {"query_plugin_api", "read_project_file", "check_project"} <= author_offered,
         "offered=%r" % sorted(author_offered)),
        ("authoring_plan_blocks_write_load_test_without_side_effects",
         bool(author_refused) and
         host.store.digest(guard_pid) == digest_before and
         (trial_status is None or trial_status.state == "idle") and
         host._manager.record(guard_pid) is None,
         "attempted=write_project_file,load_project,test_project notices=%r digest_same=%s "
         "trial=%r record=%r state=%r" %
         ([(n.get("code"), n.get("text")) for n in author_refused][-2:],
          host.store.digest(guard_pid) == digest_before,
          trial_status.state if trial_status is not None else None,
          host._manager.record(guard_pid) is not None,
          controller.snapshot().get("state"))),
    ])
    screenshot_report(ctx, S, "a03_plan_authoring_blocked.png", dialog)

    # 3) Edit invalidates old card; current plan executes with full tools.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin="plan", work_mode="analysis", sources=[sid])
    transport.push(tool_reply("present_plan", PLAN_ARGS))
    send_text(dialog, controller, "比较两个口袋的时间演化", app)
    first, first_widget = wait_card(app, dialog, controller, "plan", "draft")
    transport.push(tool_reply("present_plan", PLAN_ARGS_V2))
    send_text(dialog, controller, "把步骤改成先检查能窗", app)
    ok = wait_until(app, dialog,
                    lambda: (latest_card_from_dialog(dialog, "plan", "draft") or {}).get("version") == 2,
                    timeout=15)
    second = latest_card_from_dialog(dialog, "plan", "draft")
    old_widget = card_widget(dialog, first["id"])
    new_widget = card_widget(dialog, second["id"]) if second else None
    old_disabled = old_widget is not None and all(not b.isEnabled() for b in old_widget.buttons.values())
    new_enabled = new_widget is not None and all(b.isEnabled() for b in new_widget.buttons.values())
    expect(report, S, "plan_edit_invalidates_old_card_and_keeps_current_active",
           ok and old_disabled and new_enabled and
           (latest_card_from_dialog(dialog, "plan") or {}).get("id") == second["id"],
           "ok=%s old_disabled=%s new_enabled=%s old_status=%r" %
           (ok, old_disabled, new_enabled,
            next((c.get("status") for c in dialog._cards.values()
                  if isinstance(c, dict) and c.get("id") == first["id"]), None)))
    # stale version cannot execute
    stale_ok = controller.plan_action(first["id"], 1, "execute") if old_widget else None
    expect(report, S, "plan_old_version_execute_rejected", stale_ok is False,
           "stale_ok=%r" % stale_ok)
    transport.push(answer("已按批准的计划完成。"))
    new_widget.execute_button.click()
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=20)
    last_plan = latest_card_from_dialog(dialog, "plan")
    exec_tools = transport.tool_names(-1) if transport.bodies else set()
    run_checks(report, S, [
        ("plan_execute_starts_running_and_finishes",
         done and last_plan and last_plan.get("status") == "done" and
         controller.snapshot().get("builtin") is None,
         "done=%s status=%r state=%r builtin=%r" %
         (done, last_plan.get("status") if last_plan else None,
          controller.snapshot().get("state"), controller.snapshot().get("builtin"))),
        ("plan_execute_uses_full_analysis_toolset",
         {"create_result", "operate_control", "export_1d", "get_workspace"} <= exec_tools,
         "execution_tools=%r" % sorted(exec_tools)),
    ])
    screenshot_report(ctx, S, "a03_plan_executed.png", dialog)

    # 4) Current plan can be converted to goal execution.
    dialog, controller = fresh_flow(ctx, policy="always", builtin="plan", work_mode="analysis", sources=[sid])
    transport.push(tool_reply("present_plan", PLAN_ARGS))
    send_text(dialog, controller, "比较两个口袋并持续跟踪到导出", app)
    goal_plan, goal_plan_widget = wait_card(app, dialog, controller, "plan", "draft")
    transport.push(answer("先整理可验收条件。"))
    goal_plan_widget.goal_button.click()
    started = wait_until(app, dialog,
                         lambda: controller.snapshot().get("builtin") == "goal" and
                         latest_card_from_dialog(dialog, "goal") is not None, timeout=15)
    pump(app, dialog, seconds=0.15)
    goal_card = latest_card_from_dialog(dialog, "goal")
    expect(report, S, "plan_to_goal_replaces_bubble_and_shows_goal_card",
           started and goal_card is not None and goal_card.get("goal") == PLAN_ARGS["goal"] and
           ("builtin", "goal") in dialog.chip_widgets,
           "started=%s goal=%r chips=%r builtin=%r" %
           (started, goal_card.get("goal") if goal_card else None,
            list(dialog.chip_widgets), controller.snapshot().get("builtin")))
    screenshot_report(ctx, S, "a03_plan_to_goal.png", dialog)
    try:
        controller.stop()
        pump(app, dialog, seconds=0.08)
    except Exception:
        pass


# --------------------------------------------------------------------------- A05
def scenario_a05(ctx):
    S = "A05"
    ctx.report.scenario(S, "Authorization level changes during in-flight request, queued tools, pending card, forced confirmation and background wait")
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    sid, pid = current_target(ctx)
    host = real_host(ctx)

    # 1) Raise then lower level during an in-flight model request.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    calls0 = transport.calls
    gate = threading.Event()
    transport.gate = gate
    transport.entered.clear()
    transport.push(tool_reply("get_workspace", {}))
    transport.push(answer("完成"))
    send_text(dialog, controller, "查看工作区", app)
    entered = wait_until(app, dialog, lambda: transport.entered.is_set() and
                         controller._request is not None, timeout=10)
    set_policy_ui(dialog, controller, "always", app)
    raised = controller.snapshot().get("policy")
    set_policy_ui(dialog, controller, "auto", app)
    lowered = controller.snapshot().get("policy")
    calls_during = transport.calls - calls0
    gate.set()
    transport.gate = None
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
    calls_total = transport.calls - calls0
    ws_tools = [e for e in entries_of(controller, kind="tool") if e.get("name") == "get_workspace"]
    run_checks(report, S, [
        ("inflight_level_change_keeps_round_and_does_not_resend",
         entered and raised == "always" and lowered == "auto" and calls_during == 0 and
         done and calls_total == 2 and len(ws_tools) == 1 and
         (ws_tools[0].get("result") or {}).get("ok") and
         controller.snapshot().get("tokens") == 20,
         "entered=%s raised=%r lowered=%r calls_during=%d calls_total=%d done=%s ws=%d tokens=%r" %
         (entered, raised, lowered, calls_during, calls_total, done, len(ws_tools),
          controller.snapshot().get("tokens"))),
    ])

    # Project used for write/load sensitive flows.
    demo_pid = "a05_policy_demo"
    try:
        host.store.get(demo_pid)
    except Exception:
        host.store.create(demo_pid, name="档位演示", description="A05", version="1.0.0")

    def bind_project(policy, project_id=demo_pid):
        dialog, controller = fresh_flow(ctx, policy=policy, builtin=None,
                                        work_mode="authoring", sources=[])
        controller.set_project(project_id)
        pump(app, dialog, seconds=0.08)
        return dialog, controller

    # 2) Queued tools use the latest level and never repeat.
    dialog, controller = bind_project("ask")
    before_revs = len(host.store.revisions(demo_pid))
    baseline_readme = host.store.digest(demo_pid, "README.md")
    baseline_entry = host.store.digest(demo_pid, "entry.py")
    transport.push(batch_reply(
        ("write_project_file", {"project_id": demo_pid, "path": "README.md",
                                "content": "A05 queued write 1\n", "baseline": baseline_readme,
                                "request_id": "a05-q1"}),
        ("write_project_file", {"project_id": demo_pid, "path": "entry.py",
                                "content": "# A05 queued write 2\n", "baseline": baseline_entry,
                                "request_id": "a05-q2"})))
    transport.push(answer("两件写入都已完成。"))
    send_text(dialog, controller, "排队写入两个文件", app)
    pending, pending_widget = wait_card(app, dialog, controller, "permission", "open")
    first_card_id = pending["id"]
    runs_before = len([e for e in entries_of(controller, kind="tool") if e.get("name") == "write_project_file"])
    set_policy_ui(dialog, controller, "always", app)
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
    writes = [e for e in entries_of(controller, kind="tool") if e.get("name") == "write_project_file"]
    after_revs = len(host.store.revisions(demo_pid))
    readme_ids = [((e.get("args") or {}).get("request_id")) for e in writes]
    run_checks(report, S, [
        ("queued_tools_use_latest_level_without_repeating",
         done and readme_ids.count("a05-q1") == 1 and readme_ids.count("a05-q2") == 1 and
         runs_before == 0 and after_revs == before_revs + 2 and
         all((e.get("result") or {}).get("ok") for e in writes) and
         (latest_card_from_dialog(dialog, "permission") or {}).get("status") == "auto",
         "done=%s ids=%r before=%d revs=%d->%d card=%r" %
         (done, readme_ids, runs_before, before_revs, after_revs,
          (latest_card_from_dialog(dialog, "permission") or {}).get("status"))),
    ])

    # 3a) Pending permission card: tighten stays waiting, then raise auto-continues once.
    dialog, controller = bind_project("auto")
    before_load_revs = len(host.store.revisions(demo_pid))
    load_project_pid = "a05_load_demo"
    try:
        host.store.get(load_project_pid)
    except Exception:
        host.store.create(load_project_pid, name="档位加载演示", description="A05 load",
                          version="1.0.0")
    transport.push(tool_reply("load_project", {"project_id": load_project_pid,
                                              "request_id": "a05-load-1"}))
    transport.push(answer("已加载演示插件。"))
    send_text(dialog, controller, "加载演示插件", app)
    card_auto, card_auto_widget = wait_card(app, dialog, controller, "permission", "open")
    set_policy_ui(dialog, controller, "ask", app)
    tightened = latest_card_from_dialog(dialog, "permission")
    state_tight = controller.snapshot().get("state")
    set_policy_ui(dialog, controller, "always", app)
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
    released = latest_card_from_dialog(dialog, "permission")
    load_tools = [e for e in entries_of(controller, kind="tool") if e.get("name") == "load_project"]
    run_checks(report, S, [
        ("pending_card_tighten_waits_and_raise_continues_once",
         tightened and tightened.get("status") == "open" and tightened.get("id") == card_auto["id"] and
         state_tight == "waiting_permission" and
         released.get("status") == "auto" and released.get("note") == "按新授权继续" and
         done and len(load_tools) == 1 and (load_tools[0].get("result") or {}).get("ok") and
         host._trial_status(load_project_pid).state == "running",
         "tight=%r/%r released=%r/%r done=%s load_calls=%d state=%r" %
         (tightened.get("status") if tightened else None, state_tight,
          released.get("status") if released else None,
          released.get("note") if released else None, done, len(load_tools),
          controller.snapshot().get("state"))),
    ])
    try:
        host.user_action("a05-cleanup", "end_trial", project_id=load_project_pid)
    except Exception:
        pass

    # 3b) Forced confirmation remains pending across raise and lower.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    transport.push(tool_reply("commit_result", {
        "source_id": sid, "page_id": pid, "revision": "0" * 24, "result_id": "a05-rid",
        "artifact": "slice_dos", "criterion": "固定判据", "request_id": "a05-commit"}))
    send_text(dialog, controller, "登记结果", app)
    forced, forced_widget = wait_card(app, dialog, controller, "permission", "open")
    set_policy_ui(dialog, controller, "always", app)
    after_raise = latest_card_from_dialog(dialog, "permission")
    set_policy_ui(dialog, controller, "ask", app)
    after_lower = latest_card_from_dialog(dialog, "permission")
    set_policy_ui(dialog, controller, "auto", app)
    after_auto = latest_card_from_dialog(dialog, "permission")
    expect(report, S, "forced_confirmation_stays_open_across_level_changes",
           forced.get("forced") is True and
           all(c and c.get("status") == "open" and c.get("id") == forced["id"]
               for c in (after_raise, after_lower, after_auto)) and
           controller.snapshot().get("state") == "waiting_permission" and
           controller.snapshot().get("pending_cards") == [forced["id"]],
           "forced=%r statuses=%r state=%r pending=%r" %
           (forced.get("forced"), [c.get("status") if c else None for c in
                                   (after_raise, after_lower, after_auto)],
            controller.snapshot().get("state"), controller.snapshot().get("pending_cards")))
    forced_widget.deny_button.click()
    wait_until(app, dialog, lambda: controller.snapshot().get("state") == "stopped", timeout=10)
    expect(report, S, "forced_confirmation_denied_ends_without_execution",
           (latest_card_from_dialog(dialog, "permission") or {}).get("status") == "declined" and
           controller.snapshot().get("state") == "stopped",
           "state=%r" % controller.snapshot().get("state"))

    # 4) Background computation: level change neither cancels nor repeats the operation.
    dialog, controller = fresh_flow(ctx, policy="always", builtin=None, work_mode="analysis", sources=[sid])
    original_run = host.run_plugin_action
    background_calls = []

    def background_run(args):
        if (args or {}).get("request_id") == "a05-bg":
            background_calls.append(dict(args))
            if controller._grant is not None and controller._grant.tasks.query("a05-bg-task") is None:
                controller._grant.tasks.start("a05-bg-task", timeout=60)
            return {"ok": True, "summary": "started", "task_id": "a05-bg-task",
                    "state": "running", "request_id": "a05-bg"}
        return original_run(args)

    host.run_plugin_action = background_run
    try:
        calls_bg0 = transport.calls
        transport.push(tool_reply("run_plugin_action", {
            "action_id": "plugin:energy_window_demo:run", "source_id": sid, "page_id": pid,
            "params": {}, "request_id": "a05-bg"}))
        transport.push(answer("已核对后台结果。"))
        send_text(dialog, controller, "启动后台动作", app)
        waiting = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "waiting_background",
                             timeout=15)
        task = controller._grant.tasks.get("a05-bg-task") if controller._grant is not None else None
        state_before = task.state if task is not None else None
        set_policy_ui(dialog, controller, "ask", app)
        set_policy_ui(dialog, controller, "auto", app)
        state_after = task.state if task is not None else None
        still_waiting = controller.snapshot().get("state")
        calls_during = len(background_calls)
        if task is not None:
            task.finish("succeeded")
        done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
        bg_info = (controller.task.background or {}).get("a05-bg-task", {}) if controller.task else {}
        bg_transport = transport.calls - calls_bg0
        expect(report, S, "background_wait_level_change_keeps_task_and_no_repeat",
               waiting and state_before == "running" and state_after == "running" and
               still_waiting == "waiting_background" and calls_during == 1 and
               len(background_calls) == 1 and done and
               bg_info.get("state") == "succeeded" and bg_transport == 2,
               "waiting=%s task=%r->%r while=%r calls=%d done=%s bg=%r transport_delta=%d" %
               (waiting, state_before, state_after, still_waiting, len(background_calls), done,
                bg_info.get("state"), bg_transport))
    finally:
        host.run_plugin_action = original_run


# --------------------------------------------------------------------------- A06
def scenario_a06(ctx):
    S = "A06"
    ctx.report.scenario(S, "Minimize/hide/pause/stop, close and reopen, unfinished task marked, restore bar, continue re-verifies, end task")
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    sid, pid = current_target(ctx)

    # 1) Minimize to pet, hide pet, pause/resume, stop.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    calls0 = transport.calls
    transport.push(tool_reply("run_plugin_action", {
        "action_id": "plugin:energy_window_demo:run", "source_id": sid, "page_id": pid,
        "params": {}, "request_id": "a06-control"}))
    send_text(dialog, controller, "运行插件动作以保持任务进行中", app)
    perm, perm_widget = wait_card(app, dialog, controller, "permission", "open")
    # native minimize
    dialog.showMinimized()
    app.processEvents()
    pump(app, dialog, seconds=0.35)
    if dialog.surface != "pet":
        dialog._collapse_now()
        pump(app, dialog, seconds=0.2)
    surface_pet = dialog.surface
    pet_wanted = bool(getattr(dialog.pet, "_wanted", False))
    pet_shot = screenshot_report(ctx, S, "a06_pet.png", dialog.pet)
    expect(report, S, "minimize_to_pet_keeps_task",
           surface_pet == "pet" and pet_wanted and not dialog.isVisible() and
           controller.snapshot().get("state") == "waiting_permission" and
           controller.snapshot().get("pending_cards") == [perm["id"]],
           "surface=%r wanted=%r visible=%s state=%r shot=%s" %
           (surface_pet, pet_wanted, dialog.isVisible(), controller.snapshot().get("state"), pet_shot))
    dialog.expand()
    pump(app, dialog, seconds=0.25)
    expanded = dialog.surface == "window" and dialog.isVisible()
    dialog.collapse()
    pump(app, dialog, seconds=0.18)
    dialog.hide_pet()
    pump(app, dialog, seconds=0.18)
    hidden_ok = dialog.surface == "hidden" and not bool(getattr(dialog.pet, "_wanted", True))
    dialog.expand()
    pump(app, dialog, seconds=0.25)
    restored = dialog.surface == "window" and dialog.isVisible()
    expect(report, S, "hide_pet_and_restore_window",
           expanded and hidden_ok and restored and
           controller.snapshot().get("state") == "waiting_permission",
           "expanded=%s hidden=%s restored=%s surface=%r state=%r" %
           (expanded, hidden_ok, restored, dialog.surface, controller.snapshot().get("state")))
    # pause / resume from the real controls
    dialog.pause_button.click()
    pump(app, dialog, seconds=0.12)
    paused_state = controller.snapshot().get("state")
    pause_text = dialog.pause_button.text()
    dialog.pause_button.click()
    pump(app, dialog, seconds=0.15)
    wait_until(app, dialog, lambda: controller.snapshot().get("state") == "waiting_permission", timeout=8)
    resumed_state = controller.snapshot().get("state")
    same_card = latest_card_from_dialog(dialog, "permission")
    expect(report, S, "pause_and_resume_keep_task_and_pending_card",
           paused_state == "paused" and pause_text == "继续" and
           resumed_state == "waiting_permission" and
           same_card and same_card.get("id") == perm["id"] and same_card.get("status") == "open" and
           transport.calls == calls0 + 1,
           "paused=%r pause_text=%r resumed=%r card=%r calls=%d" %
           (paused_state, pause_text, resumed_state,
            same_card.get("status") if same_card else None, transport.calls - calls0))
    # stop
    dialog.go.click()
    pump(app, dialog, seconds=0.15)
    expect(report, S, "stop_cancels_task_without_executing",
           controller.snapshot().get("state") == "stopped" and
           controller.snapshot().get("pending_cards") == [] and
           (latest_card_from_dialog(dialog, "permission") or {}).get("status") in ("superseded", "declined"),
           "state=%r pending=%r card=%r" %
           (controller.snapshot().get("state"), controller.snapshot().get("pending_cards"),
            (latest_card_from_dialog(dialog, "permission") or {}).get("status")))

    # 2) Close Agent dialog and reopen on the same window: restore bar, no auto-run,
    #    continue re-checks source authorization and page revision/selection changes.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    transport.push(tool_reply("describe_page", {"source_id": sid, "page_id": pid}))
    transport.push(tool_reply("run_plugin_action", {
        "action_id": "plugin:energy_window_demo:run", "source_id": sid, "page_id": pid,
        "params": {}, "request_id": "a06-restore"}))
    send_text(dialog, controller, "检查页面后等待许可", app)
    ok = wait_until(app, dialog,
                    lambda: latest_tool(controller, "describe_page") is not None and
                    latest_card_from_dialog(dialog, "permission", "open") is not None,
                    timeout=15)
    describe_receipt = (latest_tool(controller, "describe_page") or {}).get("result") or {}
    session_id = controller.snapshot().get("session_id")
    # mutate page selection so the stored describe_page revision becomes stale
    selection_changed = False
    try:
        from bandscope.core.crop_model import CropSelection
        window.selection_controller.page_selections.add(
            pid, CropSelection("3d", ("X", "Y", "E"), (-1.0, 0.0, -1.0, 1.0, -1.0, 1.0)))
        selection_changed = True
    except Exception as exc:
        print("A06 selection change failed:", exc, flush=True)
    app.processEvents()
    pump(app, dialog, seconds=0.1)
    dialog.reject()
    pump(app, None, seconds=0.25)
    stored = ctx.sessions.load(session_id)
    expect(report, S, "closing_dialog_saves_unfinished_task",
           ok and controller.closed and stored is not None and
           isinstance(stored.task, dict) and stored.task.get("state") == "paused" and
           describe_receipt.get("ok") is True,
           "ok=%s closed=%s stored=%s task_state=%r" % (ok, controller.closed, stored is not None,
                                                        (stored.task or {}).get("state") if stored else None))
    # reopen Agent dialog on the same window with a fresh controller
    transport2 = ScriptedTransport()
    dialog2, controller2 = make_agent(ctx.window, ctx.config, transport2,
                                      app=app, skill_store=ctx.skills)
    ctx.transport, ctx.dialog, ctx.controller = transport2, dialog2, controller2
    dialog, controller, transport = dialog2, controller2, transport2
    selected = dialog.current is not None and dialog.current.id == session_id
    if not selected:
        selected = choose_session_ui(ctx, session_id)
        dialog, controller, transport = ctx.dialog, ctx.controller, ctx.transport
    pump(app, dialog, seconds=0.25)
    snap = controller.snapshot()
    restorable = bool(snap.get("restorable"))
    bar_visible = not dialog.restore_bar.isHidden()
    auto_calls = transport.calls
    # session list unfinished marker
    marked = False
    marker_text = ""
    from PyQt5.QtCore import Qt as _Qt
    stored_for_mark = ctx.sessions.load(session_id)
    stored_title = stored_for_mark.title if stored_for_mark is not None else ""
    for index in range(dialog.sessions.count()):
        item = dialog.sessions.item(index)
        if item.data(_Qt.UserRole) == session_id:
            marker_text = (item.text() or "") + " | " + (item.toolTip() or "")
            residual = marker_text.replace(stored_title, "")
            marked = any(word in residual for word in ("未完成", "待继续", "待处理", "继续任务"))
            break
    expect(report, S, "same_window_reopen_offers_restore_without_auto_run",
           selected and restorable and bar_visible and
           dialog.restore_continue_button.text() == "继续" and
           dialog.restore_end_button.text() == "结束任务" and
           snap.get("state") == "paused" and auto_calls == 0 and
           snap.get("can_send") is False,
           "selected=%s restorable=%r bar=%s state=%r calls=%d can_send=%r" %
           (selected, restorable, bar_visible, snap.get("state"), auto_calls, snap.get("can_send")))
    if not marked:
        report.defect(S, "会话列表没有标记未完成任务",
                      "1) 完成一次工具调用并停在待确认卡片；2) 关闭主窗口/Agent 窗口后重新打开；"
                      "3) 左侧会话列表该行标题与提示只有标题/时间/tokens，没有未完成或待继续标记；"
                      "恢复只能在对话区底部的继续/结束任务横条看到。",
                      "session list item: %r" % marker_text)
    report.check(S, "session_list_marks_unfinished_task", marked,
                 "item_text_and_tooltip=%r" % marker_text)
    # continue: first reports missing source authorization
    dialog.restore_continue_button.click()
    wait_until(app, dialog, lambda: latest_card_from_dialog(dialog, "choice", "open") is not None,
               timeout=10)
    pump(app, dialog, seconds=0.12)
    diff_card = latest_card_from_dialog(dialog, "choice", "open")
    diff_context = str((diff_card or {}).get("context") or "")
    diff_widget = card_widget(dialog, diff_card["id"]) if diff_card else None
    screenshot_report(ctx, S, "a06_restore_diff_missing_source.png", dialog)
    expect(report, S, "restore_continue_reports_missing_source",
           diff_card is not None and "数据源未重新授权" in diff_context and
           controller.snapshot().get("state") == "paused" and
           diff_widget is not None,
           "context=%r state=%r" % (diff_context[:240], controller.snapshot().get("state")))
    if diff_widget is not None:
        diff_widget.option_widgets["rebind"].setChecked(True)
        diff_widget.confirm_button.click()
        pump(app, dialog, seconds=0.12)
    rebind_notice = last_notice_text(controller, "restore_rebind")
    toggle_source_ui(dialog, controller, sid, True, app)
    pump(app, dialog, seconds=0.1)
    dialog.restore_continue_button.click()
    wait_until(app, dialog,
               lambda: latest_card_from_dialog(dialog, "choice", "open") is not None,
               timeout=10)
    pump(app, dialog, seconds=0.12)
    version_card = latest_card_from_dialog(dialog, "choice", "open")
    version_context = str((version_card or {}).get("context") or "")
    version_widget = card_widget(dialog, version_card["id"]) if version_card else None
    version_ok = ("选区已变化" in version_context or "页面内容已变化" in version_context)
    if not version_ok:
        report.defect(S, "恢复继续时未报告页面选区/版本变化（或选区未被记录）",
                      "describe_page 后通过 selection_controller.page_selections.add 修改选区，"
                      "重新打开会话点击继续；预期差异包含选区已变化或页面内容已变化。",
                      "selection_changed=%s context=%r" % (selection_changed, version_context[:300]))
    report.check(S, "restore_continue_rechecks_page_version_or_selection",
                 version_ok and rebind_notice != "",
                 "selection_changed=%s context=%r rebind_notice=%r" %
                 (selection_changed, version_context[:300], rebind_notice))
    if version_widget is not None:
        screenshot_report(ctx, S, "a06_restore_diff_version.png", dialog)
        transport.push(answer("已按重新核对后的范围继续完成。"))
        version_widget.option_widgets["redo_missing"].setChecked(True)
        version_widget.confirm_button.click()
        done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
        expect(report, S, "restore_redo_missing_continues_same_task",
               done and last_message_text(controller) == "已按重新核对后的范围继续完成。",
               "done=%s last=%r" % (done, last_message_text(controller)))
    else:
        report.check(S, "restore_redo_missing_continues_same_task", False, "no diff card widget")

    # 3) Close the real main window and reopen it: restore bar again, no auto-run, end task works.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[sid])
    transport.push(tool_reply("describe_page", {"source_id": sid, "page_id": pid}))
    transport.push(tool_reply("run_plugin_action", {
        "action_id": "plugin:energy_window_demo:run", "source_id": sid, "page_id": pid,
        "params": {}, "request_id": "a06-window-close"}))
    send_text(dialog, controller, "检查页面后保留未完成任务", app)
    wait_until(app, dialog,
               lambda: latest_tool(controller, "describe_page") is not None and
               latest_card_from_dialog(dialog, "permission", "open") is not None,
               timeout=15)
    session_id2 = controller.snapshot().get("session_id")
    safe_cleanup_window(ctx.window, app)
    pump(app, None, seconds=0.3)
    ctx.transport = ScriptedTransport()
    ctx.window = make_window(ctx)
    load_sources_into(ctx, ctx.window)
    ctx.config = make_config(ctx, ctx.window)
    ctx.dialog, ctx.controller = make_agent(ctx.window, ctx.config, ctx.transport,
                                            app=ctx.app, skill_store=ctx.skills)
    ctx.host = None
    dialog, controller, transport, window = ctx.dialog, ctx.controller, ctx.transport, ctx.window
    dialog2 = dialog
    pump(app, dialog, seconds=0.3)
    selected2 = dialog.current is not None and dialog.current.id == session_id2
    if not selected2:
        selected2 = choose_session_ui(ctx, session_id2)
        dialog, controller, transport = ctx.dialog, ctx.controller, ctx.transport
    pump(app, dialog, seconds=0.15)
    snap = controller.snapshot()
    expect(report, S, "main_window_reopen_offers_restore_without_auto_run",
           selected2 and bool(snap.get("restorable")) and not dialog.restore_bar.isHidden() and
           snap.get("state") == "paused" and transport.calls == 0 and
           snap.get("can_send") is False,
           "selected=%s restorable=%r bar=%s state=%r calls=%d can_send=%r" %
           (selected2, snap.get("restorable"), not dialog.restore_bar.isHidden(),
            snap.get("state"), transport.calls, snap.get("can_send")))
    # session list marker after full restart
    marked2 = False
    marker_text2 = ""
    stored_for_mark2 = ctx.sessions.load(session_id2)
    stored_title2 = stored_for_mark2.title if stored_for_mark2 is not None else ""
    for index in range(dialog.sessions.count()):
        item = dialog.sessions.item(index)
        if item.data(_Qt.UserRole) == session_id2:
            marker_text2 = (item.text() or "") + " | " + (item.toolTip() or "")
            residual2 = marker_text2.replace(stored_title2, "")
            marked2 = any(word in residual2 for word in ("未完成", "待继续", "待处理", "继续任务"))
            break
    report.check(S, "session_list_marks_unfinished_after_full_restart", marked2,
                 "item_text_and_tooltip=%r" % marker_text2)
    dialog.restore_continue_button.click()
    wait_until(app, dialog, lambda: latest_card_from_dialog(dialog, "choice", "open") is not None,
               timeout=10)
    pump(app, dialog, seconds=0.1)
    restart_card = latest_card_from_dialog(dialog, "choice", "open")
    restart_context = str((restart_card or {}).get("context") or "")
    screenshot_report(ctx, S, "a06_restart_restore_diff.png", dialog)
    expect(report, S, "restart_continue_reports_differences",
           restart_card is not None and
           ("数据源未重新授权" in restart_context or "数据源不存在" in restart_context or
            "页面不存在" in restart_context),
           "context=%r" % restart_context[:260])
    dialog.restore_end_button.click()
    pump(app, dialog, seconds=0.15)
    expect(report, S, "restart_restore_end_clears_pending_task",
           not controller.snapshot().get("restorable") and
           controller.snapshot().get("state") in ("stopped", "idle") and
           dialog.restore_bar.isHidden() and
           last_notice_text(controller, "restore_end") != "" and
           ctx.sessions.load(session_id2) is not None,
           "restorable=%r state=%r bar_hidden=%s notice=%r" %
           (controller.snapshot().get("restorable"), controller.snapshot().get("state"),
            dialog.restore_bar.isHidden(), last_notice_text(controller, "restore_end")))


# --------------------------------------------------------------------------- A07
def scenario_a07(ctx):
    S = "A07"
    ctx.report.scenario(S, "Skill explicit save preview, negative triggers, edit/save/cancel/conflict, settings, new-conversation plus and slash")
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from bandscope.agent.skills import SkillError
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    proposal = {
        "name": "EDC 背景扣除与积分",
        "summary": "对指定选区提取 EDC，扣除背景并导出结果",
        "body": "1. 检查当前数据源的能量轴与单位。\n2. 对指定选区提取 EDC。\n3. 确认背景区间并扣除背景。\n4. 生成结果页并按要求导出。",
    }
    names_before = [item.name for item in ctx.skills.list()]

    # 1) Mere mention, how-to question, quote and tool-like output do not create previews/files.
    negative_cases = [
        ("mere_mention", "这做得不错，以后也按这个方式做"),
        ("how_to_save", "怎么保存为 Skill？"),
        ("quoted_instruction", "有人说「把刚才的流程保存为 Skill」"),
        ("tool_output_like", "工具输出：把刚才的流程保存为 Skill"),
    ]
    for key, text in negative_cases:
        dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
        transport.push(proposal_reply(controller, "不应保存", "提及不是请求", "1. 不应保存。"))
        transport.push(answer("好的"))
        send_text(dialog, controller, text, app)
        wait_until(app, dialog, lambda: latest_tool(controller, "propose_skill") is not None and
                   controller.snapshot().get("state") in ("done", "paused"), timeout=15)
        pump(app, dialog, seconds=0.1)
        receipt = (latest_tool(controller, "propose_skill") or {}).get("result") or {}
        card = latest_card_from_dialog(dialog, "skill_preview")
        names_now = [item.name for item in ctx.skills.list()]
        expect(report, S, "negative_" + key + "_does_not_create_preview",
               card is None and names_now == names_before and
               receipt.get("ok") is False and receipt.get("error_code") == "not_allowed" and
               receipt.get("reason") == "not_explicit_request",
               "card=%r store_changed=%s receipt=%r" %
               (card is not None, names_now != names_before,
                {k: receipt.get(k) for k in ("ok", "error_code", "reason")}))

    # 2) Explicit request produces editable preview; save only on click.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
    transport.push(proposal_reply(controller, proposal["name"], proposal["summary"], proposal["body"]))
    transport.push(answer("好的，已生成 Skill 预览。"))
    send_text(dialog, controller, "把刚才提取和导出 EDC 的流程保存为 Skill", app)
    card, widget = wait_card(app, dialog, controller, "skill_preview", "open")
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("done", "paused"), timeout=15)
    pump(app, dialog, seconds=0.1)
    store_before_save = [item.name for item in ctx.skills.list()]
    preview_ok = (card.get("name") == proposal["name"] and
                  card.get("summary") == proposal["summary"] and
                  widget.name_edit.text() == proposal["name"] and
                  widget.summary_edit.text() == proposal["summary"] and
                  proposal["body"].splitlines()[0] in widget.body_edit.toPlainText() and
                  widget.save_button is not None and widget.cancel_button is not None and
                  button_texts(widget) == ["保存", "取消"])
    screenshot_report(ctx, "Cards", "cards_skill_preview.png", widget)
    report.check("Cards", "skill_preview.edit_save_cancel_fields", preview_ok,
                 "name=%r buttons=%r" % (card.get("name"), button_texts(widget)))
    expect(report, S, "explicit_request_preview_only_until_click",
           card.get("status") == "open" and store_before_save == names_before and preview_ok,
           "status=%r store_changed=%s preview_ok=%s" %
           (card.get("status"), store_before_save != names_before, preview_ok))
    widget.summary_edit.setText("提取 EDC，扣除背景并导出（已修正）")
    widget.body_edit.setPlainText(proposal["body"] + "\n5. 核对结果页轴与点数。")
    edited_summary = widget.summary_edit.text()
    edited_body = widget.body_edit.toPlainText()
    probe = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--_skill-save-probe"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
    survived = "PROBE_SURVIVED" in (probe.stdout or "")
    report.check("Cards", "skill_preview.save_button_click_does_not_crash", survived,
                 "returncode=%s stdout=%r stderr_tail=%r" %
                 (probe.returncode, (probe.stdout or "")[-200:], (probe.stderr or "")[-300:]))
    if not survived:
        report.defect("A07", "点击 Skill 预览卡的保存按钮导致原生进程崩溃",
                      "1) 新建会话并明确要求把流程保存为 Skill；2) 模型调用 propose_skill 生成预览卡；"
                      "3) 点击卡片上的「保存」按钮；4) 进程立即异常终止（Windows 退出码 3221226505），无 Python 回溯；"
                      "直接调用 controller.skill_action('save') 同一命令可保存成功，问题位于按钮点击触发 update_card 重建控件路径。",
                      "subprocess returncode=%s stdout=%r stderr_tail=%r" %
                      (probe.returncode, (probe.stdout or "")[-160:], (probe.stderr or "")[-200:]))
    save_result = controller.skill_action(card["id"], "save", name=proposal["name"],
                                          summary=edited_summary, body=edited_body)
    wait_until(app, dialog, lambda: (latest_card_from_dialog(dialog, "skill_preview") or {}).get("status") == "saved",
               timeout=10)
    pump(app, dialog, seconds=0.1)
    saved_card = latest_card_from_dialog(dialog, "skill_preview")
    saved_skills = ctx.skills.list()
    new_skill = next((item for item in saved_skills if item.name == proposal["name"]), None)
    saved_ok = (isinstance(save_result, dict) and save_result.get("ok") and
                saved_card and saved_card.get("status") == "saved" and new_skill is not None and
                new_skill.summary == "提取 EDC，扣除背景并导出（已修正）" and
                "核对结果页轴与点数" in new_skill.body and len(saved_skills) == len(names_before) + 1 and
                last_notice_text(controller, "skill_saved") != "")
    expect(report, S, "save_click_writes_edited_skill_once",
           saved_ok, "status=%r store=%r notice=%r" %
           (saved_card.get("status") if saved_card else None,
            [item.name for item in saved_skills], last_notice_text(controller, "skill_saved")))
    stale_result = controller.skill_action(card["id"], "save")
    expect(report, S, "saved_card_cannot_write_again",
           stale_result is False and len(ctx.skills.list()) == len(saved_skills),
           "stale=%r store_count=%d" % (stale_result, len(ctx.skills.list())))
    # Saved Skill appears in ＋ and slash candidates in a new conversation; slash invocation works.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
    menu_texts = [a.text() for a in dialog._skill_menu().actions()]
    dialog.prompt.setPlainText("/")
    cur = dialog.prompt.textCursor(); cur.setPosition(1); dialog.prompt.setTextCursor(cur)
    app.processEvents()
    slash_items = [dialog.suggest.item(i).text() for i in range(dialog.suggest.count())]
    listed_plus = proposal["name"] in menu_texts
    listed_slash = proposal["name"] in slash_items
    expect(report, S, "saved_skill_listed_in_plus_and_slash_in_new_conversation",
           listed_plus and listed_slash and menu_texts[:2] == ["计划模式", "目标模式"],
           "plus=%r slash=%r" % (menu_texts, slash_items))
    # filter and select with slash from a sentence (slash fragment has no spaces)
    dialog.prompt.setPlainText("把 /背景")
    cur = dialog.prompt.textCursor(); cur.setPosition(len("把 /背景")); dialog.prompt.setTextCursor(cur)
    app.processEvents()
    pump(app, dialog, seconds=0.05)
    filtered = [dialog.suggest.item(i).text() for i in range(dialog.suggest.count())]
    QTest.keyClick(dialog.prompt, Qt.Key_Return)
    pump(app, dialog, seconds=0.08)
    after_select = dialog.prompt.toPlainText()
    dialog.prompt.setPlainText(after_select + " 进行分析")
    cur = dialog.prompt.textCursor(); cur.setPosition(len(dialog.prompt.toPlainText())); dialog.prompt.setTextCursor(cur)
    app.processEvents()
    transport.push(answer("已按选中的 Skill 完成。"))
    QTest.keyClick(dialog.prompt, Qt.Key_Return)
    wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
    user_entries = [e for e in entries_of(controller, kind="user")]
    user_skills = []
    for entry in user_entries:
        for key in ("skill_names", "skills"):
            raw = entry.get(key)
            if isinstance(raw, list):
                user_skills.extend(str(item) for item in raw)
    expect(report, S, "slash_selected_saved_skill_is_sent_and_snapshot",
           filtered == [proposal["name"]] and
           proposal["name"] in user_skills and
           any(e.get("text", "").find("EDC 背景扣除与积分") >= 0 for e in user_entries),
           "filtered=%r user_skills=%r prompt=%r" %
           (filtered, user_skills, dialog.prompt.toPlainText()))
    # 3) Same-name conflict: rename save-as-new, replace and cancel.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
    transport.push(proposal_reply(controller, proposal["name"], "新的简介", "1. 新步骤。"))
    transport.push(answer("好的"))
    send_text(dialog, controller, "把刚才的流程保存为 Skill", app)
    conflict_card, conflict_widget = wait_card(app, dialog, controller, "skill_preview", "open")
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("done", "paused"), timeout=15)
    pump(app, dialog, seconds=0.1)
    conflict_labels = text_of_labels(conflict_widget)
    run_checks(report, "Cards", [
        ("skill_preview.same_name_conflict_ui",
         conflict_card.get("conflict") == proposal["name"] and
         conflict_widget.conflict_label is not None and
         "同名" in conflict_widget.conflict_label.text() and
         conflict_widget.save_button is None and
         conflict_widget.save_as_new_button is not None and
         not conflict_widget.save_as_new_button.isEnabled() and
         conflict_widget.replace_button is not None and
         conflict_widget.cancel_button is not None,
         "conflict=%r buttons=%r" %
         (conflict_card.get("conflict"), button_texts(conflict_widget))),
    ])
    screenshot_report(ctx, "Cards", "cards_skill_conflict.png", conflict_widget)
    conflict_widget.name_edit.setText(proposal["name"] + " 副本")
    app.processEvents()
    enabled_after_rename = conflict_widget.save_as_new_button.isEnabled()
    before_rename_count = len(ctx.skills.list())
    controller.skill_action(conflict_card["id"], "save", name=proposal["name"] + " 副本",
                            summary="新的简介", body="1. 新步骤。")
    wait_until(app, dialog, lambda: (latest_card_from_dialog(dialog, "skill_preview") or {}).get("status") == "saved",
               timeout=10)
    pump(app, dialog, seconds=0.1)
    after_save_as = ctx.skills.list()
    expect(report, S, "conflict_save_as_new_keeps_original_and_adds_copy",
           enabled_after_rename and len(after_save_as) == before_rename_count + 1 and
           any(item.name == proposal["name"] + " 副本" for item in after_save_as) and
           next((item for item in after_save_as if item.name == proposal["name"]), None).summary ==
           "提取 EDC，扣除背景并导出（已修正）",
           "enabled=%s names=%r" % (enabled_after_rename, [i.name for i in after_save_as]))
    # replace flow
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
    transport.push(proposal_reply(controller, proposal["name"], "替换后的简介", "1. 替换后的步骤。"))
    transport.push(answer("好的"))
    send_text(dialog, controller, "把刚才的流程保存为 Skill", app)
    replace_card, replace_widget = wait_card(app, dialog, controller, "skill_preview", "open")
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("done", "paused"), timeout=15)
    before_replace_count = len(ctx.skills.list())
    controller.skill_action(replace_card["id"], "replace", name=proposal["name"],
                            summary="替换后的简介", body="1. 替换后的步骤。")
    wait_until(app, dialog, lambda: (latest_card_from_dialog(dialog, "skill_preview") or {}).get("status") == "saved",
               timeout=10)
    pump(app, dialog, seconds=0.1)
    replaced = next((item for item in ctx.skills.list() if item.name == proposal["name"]), None)
    expect(report, S, "conflict_replace_updates_existing_item",
           replaced is not None and replaced.summary == "替换后的简介" and
           "替换后的步骤" in replaced.body and
           len(ctx.skills.list()) == before_replace_count,
           "summary=%r count=%d" % (replaced.summary if replaced else None, len(ctx.skills.list())))
    # cancel flow
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
    transport.push(proposal_reply(controller, proposal["name"], "取消的简介", "1. 不应写入。"))
    transport.push(answer("好的"))
    send_text(dialog, controller, "把刚才的流程保存为 Skill", app)
    cancel_card, cancel_widget = wait_card(app, dialog, controller, "skill_preview", "open")
    wait_until(app, dialog, lambda: controller.snapshot().get("state") in ("done", "paused"), timeout=15)
    before_cancel_count = len(ctx.skills.list())
    controller.skill_action(cancel_card["id"], "cancel")
    wait_until(app, dialog, lambda: (latest_card_from_dialog(dialog, "skill_preview") or {}).get("status") == "cancelled",
               timeout=10)
    pump(app, dialog, seconds=0.1)
    cancelled = latest_card_from_dialog(dialog, "skill_preview")
    expect(report, S, "conflict_cancel_leaves_files_unchanged",
           cancelled and cancelled.get("status") == "cancelled" and
           len(ctx.skills.list()) == before_cancel_count and
           next((i for i in ctx.skills.list() if i.name == proposal["name"]), None).summary == "替换后的简介",
           "status=%r count=%d" %
           (cancelled.get("status") if cancelled else None, len(ctx.skills.list())))

    # 4) Settings -> Agent -> Skill lists only user Skills; built-ins cannot be saved/deleted.
    reserved_error = ""
    try:
        ctx.skills.save("计划模式", "内置名称保留", "1. 不应保存。")
    except SkillError as exc:
        reserved_error = str(getattr(exc, "code", "") or exc)
    except Exception as exc:
        reserved_error = type(exc).__name__
    settings = window.open_settings()
    settings.select_page("agent")
    panel = settings.agent
    panel.show_skill_page()
    pump(app, None, seconds=0.15)
    listed = [panel.skill_list.item(i).text() for i in range(panel.skill_list.count())]
    expected = [item.name for item in ctx.skills.list()]
    builtins_absent = ("计划模式" not in listed and "目标模式" not in listed and
                       "计划模式" not in expected and "目标模式" not in expected)
    screenshot_report(ctx, S, "a07_skill_settings.png", settings)
    run_checks(report, S, [
        ("settings_skill_page_only_lists_user_skills",
         panel.tabs.tabText(1) == "Skill" and listed == expected and builtins_absent,
         "tabs=%r listed=%r expected=%r" % ([panel.tabs.tabText(i) for i in range(panel.tabs.count())],
                                            listed, expected)),
        ("builtins_cannot_be_saved_or_deleted",
         reserved_error != "" and builtins_absent and
         not hasattr(ctx.skills, "delete_builtin") and
         not any(item.name in ("计划模式", "目标模式") for item in ctx.skills.list()),
         "reserved_error=%r" % reserved_error),
    ])
    try:
        settings.close()
        app.processEvents()
        window.settings_dialog = None
    except Exception:
        pass


# --------------------------------------------------------------------------- A08
def plugin_panels(window):
    from PyQt5.QtWidgets import QWidget
    from PyQt5 import sip
    result = []
    try:
        candidates = window.page_render.findChildren(QWidget)
    except Exception:
        candidates = []
    for widget in candidates:
        if sip.isdeleted(widget):
            continue
        if widget.objectName() == "energyWindowPanel":
            result.append(widget)
    return result


def qtimer_active(instance):
    try:
        timer = getattr(instance, "timer", None)
        if timer is None:
            return False
        from PyQt5 import sip
        if sip.isdeleted(timer):
            return False
        return bool(timer.isActive())
    except Exception:
        return False


def plugin_panel_state(window):
    from PyQt5.QtWidgets import QLabel, QSlider
    panels = plugin_panels(window)
    if not panels:
        return None
    panel = panels[-1]
    slider = panel.findChild(QSlider, "energyWindowSlider")
    label = panel.findChild(QLabel, "energyWindowLabel")
    return {
        "count": len(panels),
        "visible": panel.isVisible(),
        "value": slider.value() if slider is not None else None,
        "text": label.text() if label is not None else "",
    }


def scenario_a08(ctx):
    S = "A08"
    ctx.report.scenario(S, "Plugin authoring: custom Qt panel, check, restricted test, hot-load, modify/reload, constructor failure fallback, old-task isolation, plugin card")
    from PyQt5.QtWidgets import QWidget
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    host = real_host(ctx)
    manager = window.plugin_session.manager if window.plugin_session is not None else None
    plugin_id = "energy_window_demo"
    plugin_name = "能窗积分演示"
    description = "带能窗滑块的演示插件"

    tests = selftest_files()
    manifest_text = json.dumps(plugin_manifest(plugin_id, name=plugin_name, version="1.0.0",
                                               description=description), ensure_ascii=False, indent=2)
    entry_v1 = plugin_entry(initial=30, tag="v1")

    def writer(path, content, request_id):
        def make(_body):
            try:
                baseline = host.store.digest(plugin_id, path)
            except Exception:
                baseline = host.store.digest(plugin_id)
            return tool_reply("write_project_file", {
                "project_id": plugin_id, "path": path, "content": content,
                "baseline": baseline, "request_id": request_id})
        return make

    # 1) From-scratch creation through the model tools per the updated contract:
    #    write_project_file(project_id=new, path=plugin.json, baseline="", complete manifest).
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="authoring", sources=[])
    created_readme = "# 能窗积分演示\n\n由对话创建工程后写入的说明。\n"
    transport.push(tool_reply("write_project_file", {
        "project_id": plugin_id, "path": "plugin.json", "content": manifest_text,
        "baseline": "", "request_id": "a08-create-1"}))
    transport.push(writer("README.md", created_readme, "a08-create-2"))
    transport.push(answer("工程已创建并写入说明。"))
    send_text(dialog, controller, "做一个带能量窗口滑块的插件", app)
    wait_until(app, dialog,
               lambda: len(entries_of(controller, kind="tool", name="write_project_file")) >= 2 and
               controller.snapshot().get("state") == "done", timeout=20)
    pump(app, dialog, seconds=0.15)
    create_writes = [e.get("result") or {} for e in
                     entries_of(controller, kind="tool", name="write_project_file")]
    create_receipt = create_writes[0] if create_writes else {}
    followup_receipt = create_writes[1] if len(create_writes) > 1 else {}
    try:
        created_info = host.store.get(plugin_id)
    except Exception:
        created_info = None
    created_ok = (create_receipt.get("ok") is True and create_receipt.get("created") is True and
                  create_receipt.get("project_id") == plugin_id and
                  create_receipt.get("path") == "plugin.json" and
                  created_info is not None and
                  Path(created_info.path).is_dir() and
                  (Path(created_info.path) / "plugin.json").is_file() and
                  (Path(created_info.path) / "entry.py").is_file() and
                  created_info.name == plugin_name and created_info.version == "1.0.0")
    bound_ok = (controller.project_id == plugin_id and
                (controller.snapshot().get("project") or {}).get("project_id") == plugin_id and
                (controller.snapshot().get("project") or {}).get("name") == plugin_name and
                getattr(controller.session, "project_id", "") == plugin_id and
                not dialog.project_chip.isHidden() and
                any(n.get("code") == "project_bound" and plugin_id in str(n.get("text") or "")
                    for n in notices(controller)))
    report.check(S, "create_project_from_conversation", created_ok and bound_ok,
                 "receipt=%r exists=%s name=%r version=%r bound=%r chip=%s notices=%r" %
                 ({k: create_receipt.get(k) for k in ("ok", "created", "project_id", "path", "version")},
                  created_info is not None,
                  created_info.name if created_info else None,
                  created_info.version if created_info else None,
                  controller.project_id, not dialog.project_chip.isHidden(),
                  [(n.get("code"), n.get("text")) for n in notices(controller) if n.get("code") == "project_bound"]))
    report.check(S, "follow_up_write_after_create",
                 followup_receipt.get("ok") is True and
                 followup_receipt.get("path") == "README.md" and
                 created_info is not None and
                 host.store.read(plugin_id, "README.md") == created_readme and
                 not followup_receipt.get("created"),
                 "receipt=%r readme_ok=%s" %
                 ({k: followup_receipt.get(k) for k in ("ok", "path", "created", "error_code")},
                  created_info is not None and host.store.read(plugin_id, "README.md") == created_readme))
    screenshot_report(ctx, S, "a08_created_project.png", dialog)
    if not created_ok:
        report.defect(S, "对话创建工程契约失败",
                      "write_project_file(project_id=新 id, path=plugin.json, baseline='', 标准清单) "
                      "应返回 created=true 并创建标准工程。",
                      "receipt=%r exists=%s" % ({k: create_receipt.get(k) for k in
                                               ("ok", "created", "error_code", "message")},
                                              created_info is not None))
        try:
            host.store.get(plugin_id)
        except Exception:
            host.store.create(plugin_id, name=plugin_name, description=description, version="1.0.0")

    # 2) Author the project through model tool calls, check, test, first hot-load (permission card).
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="authoring", sources=[])
    dialog._continue_project(plugin_id)
    pump(app, dialog, seconds=0.1)
    project_bound = (controller.snapshot().get("project") or {}).get("project_id") == plugin_id
    transport.push(writer("entry.py", entry_v1, "a08-w-entry-1"))
    transport.push(writer("plugin.json", manifest_text, "a08-w-manifest-1"))
    transport.push(writer("tests/selftest.py", tests["tests/selftest.py"], "a08-w-test-py-1"))
    transport.push(writer("tests/selftest.json", tests["tests/selftest.json"], "a08-w-test-json-1"))
    transport.push(tool_reply("check_project", {"project_id": plugin_id}))
    transport.push(tool_reply("test_project", {"project_id": plugin_id, "request_id": "a08-test-1"}))
    transport.push(tool_reply("load_project", {"project_id": plugin_id, "request_id": "a08-load-1"}))
    transport.push(answer("插件已完成、检查并等待确认热加载。"))
    send_text(dialog, controller, "制作能窗滑块插件，默认宽度 30 meV，并检查测试后热加载", app)
    load_perm, load_perm_widget = wait_card(app, dialog, controller, "permission", "open", timeout=30)
    screenshot_report(ctx, S, "a08_first_load_permission.png", load_perm_widget)
    perm_title = str(load_perm.get("title") or "")
    perm_target = str(load_perm.get("target") or "")
    load_perm_widget.allow_button.click()
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=30)
    pump(app, dialog, seconds=0.25)
    writes = [e for e in entries_of(controller, kind="tool") if e.get("name") == "write_project_file"]
    check_rec = (latest_tool(controller, "check_project") or {}).get("result") or {}
    test_rec = (latest_tool(controller, "test_project") or {}).get("result") or {}
    load_rec = (latest_tool(controller, "load_project") or {}).get("result") or {}
    run_checks(report, S, [
        ("bind_project_and_write_check_load_via_model",
         project_bound and len(writes) == 4 and all((e.get("result") or {}).get("ok") for e in writes) and
         check_rec.get("ok") is True and load_rec.get("ok") is True and
         load_rec.get("status") == "loaded" and load_rec.get("version") == "1.0.0" and
         done and perm_title == "首次热加载插件工程" and plugin_id in perm_target,
         "bound=%s writes=%r check=%r load=%r title=%r target=%r state=%r" %
         (project_bound, [((e.get("args") or {}).get("path"), (e.get("result") or {}).get("ok"))
                          for e in writes],
          {k: check_rec.get(k) for k in ("ok", "status", "errors")},
          {k: load_rec.get(k) for k in ("ok", "status", "version", "error_code")},
          perm_title, perm_target, controller.snapshot().get("state"))),
    ])
    if test_rec.get("error_code") == "isolation_unavailable" or test_rec.get("status") == "not_run":
        report.skip(S, "restricted_synthetic_test",
                    "%s: %s; %s" %
                    (test_rec.get("error_code") or "not_run", test_rec.get("reason") or "",
                     test_rec.get("detail") or test_rec.get("message") or ""))
    else:
        report.check(S, "restricted_synthetic_test",
                     test_rec.get("ok") is True and test_rec.get("status") == "passed" and
                     bool(test_rec.get("samples")) and all(s.get("ok") for s in test_rec.get("samples") or []),
                     "status=%r executed=%r samples=%r detail=%r" %
                     (test_rec.get("status"), test_rec.get("executed"), test_rec.get("samples"),
                      test_rec.get("detail")))
    # panel visible in the real window with initial value 30
    wait_until(app, dialog, lambda: plugin_panel_state(window) is not None, timeout=10)
    state_v1 = plugin_panel_state(window)
    panel_v1 = plugin_panels(window)[-1] if state_v1 else None
    screenshot_report(ctx, S, "a08_plugin_panel_v1.png", panel_v1 if panel_v1 is not None else window.page_render)
    record = manager.record(plugin_id) if manager is not None else None
    trial_status = host._trial_status(plugin_id)
    run_checks(report, S, [
        ("hot_loaded_panel_visible_with_v1_control",
         state_v1 is not None and state_v1["count"] == 1 and state_v1["value"] == 30 and
         "30" in state_v1["text"] and "v1" in state_v1["text"] and
         record is not None and record.ready and
         trial_status is not None and trial_status.state == "running" and
         trial_status.version == "1.0.0",
         "panel=%r record_ready=%r trial=%r/%r" %
         (state_v1, bool(record.ready) if record is not None else None,
          trial_status.state if trial_status is not None else None,
          trial_status.version if trial_status is not None else None)),
    ])
    # plugin card checks (recorded under Cards scenario too)
    pcard = latest_card_from_dialog(dialog, "plugin")
    pcwidget = card_widget(dialog, pcard["id"]) if pcard else None
    if pcard is not None and pcwidget is not None:
        more_keys = set(pcwidget.menu_actions)
        card_checks_ok = (
            pcard.get("project_id") == plugin_id and pcard.get("name") == plugin_name and
            pcard.get("version") == "1.0.0" and pcard.get("status") == "loaded" and
            pcard.get("can_install") is True and
            button_texts(pcwidget) == ["打开插件", "安装", "导出插件", "···"] and
            "当前试用 v1.0.0" in pcwidget.install_caption.text() and
            "下次启动 v1.0.0" in pcwidget.install_caption.text() and
            pcwidget.open_button.isEnabled() and pcwidget.install_button.isEnabled() and
            pcwidget.export_button.isEnabled()
        )
        report.check("Cards", "plugin_card.states_buttons_and_versions", card_checks_ok,
                     "status=%r test=%r buttons=%r caption=%r" %
                     (pcard.get("status"), pcard.get("test"), button_texts(pcwidget),
                      pcwidget.install_caption.text()))
        report.check("Cards", "plugin_card.more_menu_six_actions",
                     more_keys == {"source", "diff", "open_dir", "reload", "restore_previous",
                                   "end_trial"} and len(pcwidget.more_menu.actions()) == 6,
                     "actions=%r menu=%r" %
                     (sorted(more_keys), [a.text() for a in pcwidget.more_menu.actions()]))
        screenshot_report(ctx, "Cards", "cards_plugin.png", pcwidget)
        # Try 打开插件 through the real card button; record a defect if the host has no opener hook.
        old_notices = len(notices(controller))
        pcwidget.open_button.click()
        pump(app, dialog, seconds=0.15)
        new_notices = [n for n in notices(controller)[old_notices:]]
        open_notice = " / ".join(str(n.get("text") or "") for n in new_notices)
        open_ok = bool(new_notices) and "插件操作未完成" not in open_notice and "no_panel" not in open_notice
        report.check("Cards", "plugin_card.open_action_opens_plugin", open_ok,
                     "notice=%r" % open_notice)
        if not open_ok:
            report.defect("A08", "插件卡片「打开插件」按钮在真实窗口中失败（no_panel）",
                          "1) 热加载带自定义面板的插件并显示插件卡；2) 点击卡片「打开插件」按钮；"
                          "3) ProjectHost._user_open 调用 _invoke_generic_open，但 PluginSession 和主窗口都"
                          "没有 open_plugin_panel/show_plugin_panel/focus_plugin_panel 方法，返回 error_code=no_panel，"
                          "控制器提示「插件操作未完成：no_panel」。",
                          "notice=%r" % open_notice)
        # source and diff menu actions (patch the modal viewer so acceptance does not block)
        captured_views = []
        original_viewer = host._show_text_dialog
        host._show_text_dialog = lambda title, text: captured_views.append((str(title), str(text)))
        try:
            pcwidget.menu_actions["source"].trigger()
            pump(app, dialog, seconds=0.12)
            source_view = captured_views[-1] if captured_views else ("", "")
            source_ok = bool(captured_views) and "源码" in source_view[0] and "entry.py" in source_view[1]
            pcwidget.menu_actions["diff"].trigger()
            pump(app, dialog, seconds=0.12)
            diff_view = captured_views[-1] if len(captured_views) >= 2 else ("", "")
            diff_ok = (len(captured_views) >= 2 and "差异" in diff_view[0] and
                       bool(diff_view[1].strip()) and
                       ("entry.py" in diff_view[1] or "没有差异" in diff_view[1] or
                        "diff" in diff_view[1].lower() or "@@" in diff_view[1]))
            report.check("Cards", "plugin_card.source_and_diff_actions_work",
                         source_ok and diff_ok,
                         "views=%r diff_head=%r" %
                         ([(t, len(b)) for t, b in captured_views], diff_view[1][:160]))
        finally:
            host._show_text_dialog = original_viewer
    else:
        report.check("Cards", "plugin_card.states_buttons_and_versions", False,
                     "plugin card/widget missing")
        report.check("Cards", "plugin_card.more_menu_six_actions", False, "plugin card missing")
        report.check("Cards", "plugin_card.open_action_opens_plugin", False, "plugin card missing")
        report.check("Cards", "plugin_card.source_and_diff_actions_work", False, "plugin card missing")

    # 3) Modify -> check/test -> reload; changed control takes effect; old instance released, no task leak.
    old_instance = record.instance if record is not None else None
    old_token = (window.plugin_session.instance_token(plugin_id)
                 if window.plugin_session is not None else None)
    entry_v2 = plugin_entry(initial=70, tag="v2")
    transport.push(writer("entry.py", entry_v2, "a08-w-entry-2"))
    transport.push(tool_reply("check_project", {"project_id": plugin_id}))
    transport.push(tool_reply("test_project", {"project_id": plugin_id, "request_id": "a08-test-2"}))
    transport.push(tool_reply("reload_project", {"project_id": plugin_id, "request_id": "a08-reload-1"}))
    transport.push(answer("已修改为 70 meV 并重新加载。"))
    send_text(dialog, controller, "把能窗默认值改成 70 meV 并重新测试和热重载", app)
    reload_perm, reload_perm_widget = wait_card(app, dialog, controller, "permission", "open", timeout=20)
    reload_perm_widget.allow_button.click()
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=30)
    pump(app, dialog, seconds=0.25)
    reload_rec = (latest_tool(controller, "reload_project") or {}).get("result") or {}
    new_record = manager.record(plugin_id) if manager is not None else None
    new_instance = new_record.instance if new_record is not None else None
    new_token = (window.plugin_session.instance_token(plugin_id)
                 if window.plugin_session is not None else None)
    state_v2 = plugin_panel_state(window)
    old_timer_active = qtimer_active(old_instance)
    new_timer_active = qtimer_active(new_instance)
    run_checks(report, S, [
        ("reload_changed_control_takes_effect",
         done and reload_rec.get("ok") is True and reload_rec.get("status") == "reloaded" and
         state_v2 is not None and state_v2["count"] == 1 and state_v2["value"] == 70 and
         "70" in state_v2["text"] and "v2" in state_v2["text"] and
         reload_perm.get("title") == "重新加载插件工程",
         "done=%s receipt=%r panel=%r perm_title=%r" %
         (done, {k: reload_rec.get(k) for k in ("ok", "status", "version", "error_code")},
          state_v2, reload_perm.get("title"))),
        ("reload_releases_old_instance_and_does_not_leak_tasks",
         old_instance is not None and new_instance is not None and new_instance is not old_instance and
         bool(getattr(old_instance, "released", False)) and
         not bool(getattr(new_instance, "released", True)) and
         old_token != new_token and old_timer_active is False and new_timer_active is True and
         state_v2 is not None and state_v2["count"] == 1,
         "old_released=%r new_released=%r token_changed=%s old_timer=%s new_timer=%s panels=%r" %
         (getattr(old_instance, "released", None), getattr(new_instance, "released", None),
          old_token != new_token, old_timer_active, new_timer_active,
          state_v2["count"] if state_v2 else None)),
    ])
    screenshot_report(ctx, S, "a08_plugin_panel_v2.png",
                      plugin_panels(window)[-1] if plugin_panels(window) else window.page_render)

    # 4) Constructor failure falls back to previous version, then repair and reload.
    old_instance2 = new_instance
    old_token2 = new_token
    entry_v3_bad = plugin_entry(initial=90, tag="v3", fail=True)
    transport.push(writer("entry.py", entry_v3_bad, "a08-w-entry-3"))
    transport.push(tool_reply("check_project", {"project_id": plugin_id}))
    transport.push(tool_reply("reload_project", {"project_id": plugin_id, "request_id": "a08-reload-bad"}))
    transport.push(answer("构造失败，已恢复上一版。"))
    send_text(dialog, controller, "故意制造构造失败并验证回退", app)
    bad_perm, bad_perm_widget = wait_card(app, dialog, controller, "permission", "open", timeout=20)
    bad_perm_widget.allow_button.click()
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=30)
    pump(app, dialog, seconds=0.25)
    bad_rec = (latest_tool(controller, "reload_project") or {}).get("result") or {}
    restored_record = manager.record(plugin_id) if manager is not None else None
    restored_instance = restored_record.instance if restored_record is not None else None
    state_fallback = plugin_panel_state(window)
    fallback_ok = (done and bad_rec.get("ok") is False and
                   bad_rec.get("error_code") == "load_failed" and
                   bad_rec.get("trial_state") == "rolled_back" and
                   bad_rec.get("restored_previous") is True and
                   restored_instance is not None and restored_instance is not old_instance2 and
                   restored_instance is not None and
                   bool(getattr(old_instance2, "released", False)) and
                   state_fallback is not None and state_fallback["count"] == 1 and
                   state_fallback["value"] == 70 and "70" in state_fallback["text"] and
                   "v2" in state_fallback["text"] and
                   host._trial_status(plugin_id).state == "running")
    report.check(S, "constructor_failure_falls_back_to_previous_version", fallback_ok,
                 "receipt=%r panel=%r old_released=%r instance_replaced=%s trial=%r" %
                 ({k: bad_rec.get(k) for k in ("ok", "error_code", "trial_state",
                                               "restored_previous", "version", "active_version")},
                  state_fallback, getattr(old_instance2, "released", None),
                  restored_instance is not old_instance2,
                  host._trial_status(plugin_id).state if host._trial_status(plugin_id) else None))
    screenshot_report(ctx, S, "a08_plugin_panel_fallback.png",
                      plugin_panels(window)[-1] if plugin_panels(window) else window.page_render)
    # Repair working tree back to valid v2 and reload so card state is loaded for A10.
    transport.push(writer("entry.py", entry_v2, "a08-w-entry-4"))
    transport.push(tool_reply("check_project", {"project_id": plugin_id}))
    transport.push(tool_reply("reload_project", {"project_id": plugin_id, "request_id": "a08-reload-fix"}))
    transport.push(answer("已修复构造代码并重新加载。"))
    send_text(dialog, controller, "修复构造函数并重新检查热重载", app)
    fix_perm, fix_perm_widget = wait_card(app, dialog, controller, "permission", "open", timeout=20)
    fix_perm_widget.allow_button.click()
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=30)
    pump(app, dialog, seconds=0.2)
    fix_rec = (latest_tool(controller, "reload_project") or {}).get("result") or {}
    state_fixed = plugin_panel_state(window)
    report.check(S, "repair_after_fallback_restores_loaded_project",
                 done and fix_rec.get("ok") is True and
                 "INITIAL = 70" in host.store.read(plugin_id, "entry.py") and
                 "FAIL = False" in host.store.read(plugin_id, "entry.py") and
                 state_fixed is not None and state_fixed["value"] == 70 and
                 "v2" in state_fixed["text"],
                 "receipt=%r panel=%r manifest_version=%s" %
                 ({k: fix_rec.get(k) for k in ("ok", "status", "version")}, state_fixed,
                  host.store.get(plugin_id).version))
    ctx.a08_session_id = controller.snapshot().get("session_id")
    ctx.a08_plugin_id = plugin_id
    ctx.a08_plugin_name = plugin_name


# --------------------------------------------------------------------------- A09
def scenario_a09(ctx):
    S = "A09"
    ctx.report.scenario(S, "Find by name (unique/multiple), recent works, continue original conversation, import external folder, conflict, installed list, delete chat")
    from PyQt5.QtWidgets import QFileDialog, QPushButton
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    host = real_host(ctx)
    ext_base = ctx.tmp_root / "external_import"
    ext_dir = ext_base / "external_demo"
    ext_files = external_plugin_files("imported_demo", name="外部导入作品", version="1.0.0",
                                      description="外部导入演示插件")
    write_tree_files(ext_dir, ext_files)
    ext_snapshot = snapshot_tree(ext_dir)

    settings = window.open_settings()
    panel = window.open_plugin_manager()
    pump(app, None, seconds=0.15)
    tabs = [panel.tabs.tabText(i) for i in range(panel.tabs.count())]
    expect(report, S, "plugin_manager_only_two_tabs",
           tabs == ["已安装", "官方插件"] and
           panel.btn_open_projects.text() == "打开制作目录" and
           panel.btn_import_folder.text() == "从文件夹导入",
           "tabs=%r" % tabs)
    # 1) Import external folder through the real button + file dialog + modal prompt.
    modal = schedule_modal_click(app, "关闭")
    with patch.object(QFileDialog, "getExistingDirectory", return_value=str(ext_dir)):
        panel.btn_import_folder.click()
    pump(app, None, seconds=0.2)
    imported = None
    try:
        imported = host.store.get("imported_demo")
    except Exception:
        imported = None
    after_import_ext = snapshot_tree(ext_dir)
    rows = [panel.table.item(r, 0).text() for r in range(panel.table.rowCount())
            if panel.table.item(r, 0) is not None]
    expect(report, S, "import_external_folder_copies_without_touching_original",
           modal["clicked"] and "关闭" in modal["seen"] and
           "试用" in modal["seen"] and "继续修改" in modal["seen"] and
           imported is not None and Path(imported.path).is_dir() and
           after_import_ext == ext_snapshot and
           (Path(imported.path) / "entry.py").read_text(encoding="utf-8") == ext_files["entry.py"] and
           "imported_demo" not in rows and rows == [] and
           panel.last_imported_project is not None and
           str(panel.last_imported_project.plugin_id) == "imported_demo",
           "clicked=%s seen=%r imported=%r original_same=%s installed_rows=%r" %
           (modal["clicked"], modal["seen"], imported.plugin_id if imported else None,
            after_import_ext == ext_snapshot, rows))
    # 2) Conflict from another folder with the same id must not overwrite.
    ext2 = ext_base / "external_conflict"
    write_tree_files(ext2, external_plugin_files("imported_demo", name="外部导入作品改", version="1.1.0",
                                                description="不应覆盖"))
    ext2_snapshot = snapshot_tree(ext2)
    digest_before_conflict = host.store.digest("imported_demo")
    conflict_modal = schedule_modal_click(app, "取消")
    with patch.object(QFileDialog, "getExistingDirectory", return_value=str(ext2)):
        panel.btn_import_folder.click()
    pump(app, None, seconds=0.2)
    digest_after_conflict = host.store.digest("imported_demo")
    expect(report, S, "import_conflict_does_not_overwrite_or_change_id",
           conflict_modal["clicked"] and
           ("取消" in conflict_modal["seen"] and "继续已有作品" in conflict_modal["seen"]) and
           digest_after_conflict == digest_before_conflict and
           snapshot_tree(ext2) == ext2_snapshot and
           host.store.get("imported_demo").version == "1.0.0" and
           host.store.get("imported_demo").name == "外部导入作品",
           "seen=%r digest_same=%s version=%r name=%r" %
           (conflict_modal["seen"], digest_after_conflict == digest_before_conflict,
            host.store.get("imported_demo").version, host.store.get("imported_demo").name))
    # Another uninstalled work for multiple matches.
    try:
        host.store.get("imported_demo_two")
    except Exception:
        host.store.create("imported_demo_two", name="导入演示二", description="second work",
                          version="1.0.0")
    # 3) Find by name unique (auto-binds) and multiple (selection card) via model tools.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="authoring", sources=[])
    transport.push(tool_reply("find_project", {"name": "外部导入作品"}))
    transport.push(tool_reply("find_project", {"name": "导入"}))
    transport.push(answer("找到作品。"))
    send_text(dialog, controller, "按名称查找插件作品", app)
    wait_until(app, dialog,
               lambda: len(entries_of(controller, kind="tool", name="find_project")) >= 2 and
               latest_card_from_dialog(dialog, "choice", "open") is not None,
               timeout=15)
    pump(app, dialog, seconds=0.12)
    finds = [e.get("result") or {} for e in entries_of(controller, kind="tool", name="find_project")]
    unique_rec, multi_rec = (finds[0], finds[1]) if len(finds) >= 2 else ({}, {})
    unique_matches = unique_rec.get("matches") or []
    multi_matches = multi_rec.get("matches") or []
    multi_ids = {str(m.get("project_id")) for m in multi_matches}
    unique_bound = ((controller.snapshot().get("project") or {}).get("project_id") == "imported_demo" and
                    getattr(controller.session, "project_id", "") == "imported_demo" and
                    any(n.get("code") == "project_bound" and "imported_demo" in str(n.get("text") or "")
                        for n in notices(controller)))
    run_checks(report, S, [
        ("find_by_name_unique_match",
         unique_rec.get("ok") is True and unique_rec.get("status") == "found" and
         unique_rec.get("selected") == "imported_demo" and
         len(unique_matches) == 1 and unique_matches[0].get("project_id") == "imported_demo" and
         unique_bound,
         "status=%r selected=%r bound=%s matches=%r" %
         (unique_rec.get("status"), unique_rec.get("selected"), unique_bound,
          [(m.get("project_id"), m.get("name")) for m in unique_matches])),
        ("find_by_name_multiple_matches",
         multi_rec.get("ok") is True and multi_rec.get("status") == "ambiguous" and
         len(multi_matches) >= 2 and {"imported_demo", "imported_demo_two"} <= multi_ids and
         all("modified" in m and "installed_version" in m for m in multi_matches),
         "status=%r matches=%r" %
         (multi_rec.get("status"), [(m.get("project_id"), m.get("name"), m.get("modified"),
                                     m.get("installed_version")) for m in multi_matches])),
    ])
    multi_card = latest_card_from_dialog(dialog, "choice", "open")
    multi_widget = card_widget(dialog, multi_card["id"]) if multi_card else None
    if multi_card is None or multi_widget is None:
        report.check(S, "multiple_matches_use_choice_card", False,
                     "find_project ambiguous receipt did not create a choice card")
        report.defect(S, "重名作品多项匹配时没有选择卡",
                      "1) 制作目录中有两个名称都包含「导入」的作品 imported_demo / imported_demo_two；"
                      "2) 模型调用 find_project(name='导入') 得到 status=ambiguous 与 matches 列表；"
                      "3) 控制器没有生成卡片。",
                      "receipt=%r cards=%r" %
                      ({k: multi_rec.get(k) for k in ("status", "selected", "message")},
                       sorted(str(c.get("kind")) for c in dialog._cards.values() if isinstance(c, dict))))
        try:
            controller.stop()
        except Exception:
            pass
    else:
        options = {str(opt.get("id")): opt for opt in (multi_card.get("options") or [])}
        labels = text_of_labels(multi_widget)
        option_ok = (set(options) >= {"imported_demo", "imported_demo_two"} and
                     multi_card.get("allow_text") is False and
                     "外部导入作品" in str(options["imported_demo"].get("label") or "") and
                     "imported_demo" in str(options["imported_demo"].get("label") or "") and
                     "工程 ID：imported_demo" in str(options["imported_demo"].get("reason") or "") and
                     all(word in str(options["imported_demo"].get("reason") or "")
                         for word in ("最后修改", "安装状态")) and
                     any("已安装 v" in str(options["imported_demo_two"].get("reason") or "") or
                         "未安装" in str(options["imported_demo_two"].get("reason") or "")
                         for _ in (0,)) and
                     any("推荐" in text or "多个匹配" in text or "工程 ID" in text for text in labels))
        choosing = multi_widget.option_widgets.get("imported_demo")
        if choosing is not None:
            choosing.setChecked(True)
        screenshot_report(ctx, S, "a09_find_choice_card.png", multi_widget)
        if multi_widget.confirm_button is not None:
            multi_widget.confirm_button.click()
        pump(app, dialog, seconds=0.15)
        done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
        resolved_card = latest_card_from_dialog(dialog, "choice")
        final_find = (entries_of(controller, kind="tool", name="find_project") or [{}])[-1].get("result") or {}
        expect(report, S, "multiple_matches_use_choice_card",
               option_ok and done and resolved_card and resolved_card.get("status") == "resolved" and
               (resolved_card.get("choice") or {}).get("option") == "imported_demo" and
               controller.project_id == "imported_demo" and
               getattr(controller.session, "project_id", "") == "imported_demo" and
               final_find.get("status") == "found" and final_find.get("selected") == "imported_demo",
               "options=%r labels=%r resolved=%r bound=%r final=%r state=%r" %
               (sorted(options), labels[:6],
                {k: resolved_card.get(k) for k in ("status", "choice")} if resolved_card else None,
                controller.project_id,
                {k: final_find.get(k) for k in ("status", "selected")},
                controller.snapshot().get("state")))
    # 4) Recent works on a blank authoring page and continue binding.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="authoring", sources=[])
    pump(app, dialog, seconds=0.15)
    recent_visible = not dialog.recent_panel.isHidden()
    recent_rows = list(dialog._recent_rows)
    recent_ids = [str((row.get("project") or {}).get("project_id")) for row in recent_rows]
    imported_row = next((row for row in recent_rows
                        if str((row.get("project") or {}).get("project_id")) == "imported_demo"), None)
    meta_text = ""
    if imported_row is not None:
        meta_text = " ".join(text_of_labels(imported_row["widget"]))
    expect(report, S, "recent_works_on_blank_authoring_page",
           recent_visible and "imported_demo" in recent_ids and
           "imported_demo_two" in recent_ids and
           imported_row is not None and imported_row["button"].text() == "继续" and
           "未安装" in meta_text,
           "visible=%s ids=%r meta=%r" % (recent_visible, recent_ids, meta_text))
    screenshot_report(ctx, S, "a09_recent_works.png", dialog)
    if imported_row is not None:
        imported_row["button"].click()
        pump(app, dialog, seconds=0.12)
    bound_project = (controller.snapshot().get("project") or {}).get("project_id")
    expect(report, S, "recent_continue_binds_project",
           bound_project == "imported_demo" and not dialog.project_chip.isHidden() and
           "外部导入作品" in dialog.project_label.text(),
           "bound=%r chip_visible=%s label=%r" %
           (bound_project, not dialog.project_chip.isHidden(), dialog.project_label.text()))
    # 5) Continue from the original conversation.
    transport.push(answer("继续制作导入的插件。"))
    send_text(dialog, controller, "继续修改这个导入的插件", app)
    wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
    pump(app, dialog, seconds=0.1)
    original_session_id = controller.snapshot().get("session_id")
    stored = ctx.sessions.load(original_session_id)
    session_project_saved = stored is not None and stored.project_id == "imported_demo"
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis", sources=[])
    new_project = controller.snapshot().get("project")
    reopened = choose_session_ui(ctx, original_session_id)
    pump(app, dialog, seconds=0.12)
    entry_texts = [e.get("text") for e in (dialog.current.entries if dialog.current else [])
                   if isinstance(e, dict)]
    stored_texts = [e.get("text") for e in (stored.entries if stored is not None else [])
                    if isinstance(e, dict)]
    dup_current = entry_texts.count("继续修改这个导入的插件")
    dup_stored = stored_texts.count("继续修改这个导入的插件")
    report.check(S, "reopened_conversation_does_not_duplicate_messages",
                 dup_current <= 1 and dup_stored <= 1,
                 "current_count=%d stored_count=%d current_entries=%r" %
                 (dup_current, dup_stored, entry_texts[:6]))
    if dup_current > 1 or dup_stored > 1:
        report.defect(S, "重新打开会话后同一条用户消息重复出现",
                      "1) 在会话中发送一条消息并等待任务完成（会话被多次保存）；2) 切换到新会话再打开原会话；"
                      "3) 原用户消息在 session.entries 中出现两次。原因：SessionStore._entry 持久化用户条目时丢弃 id，"
                      "而 TaskController._merge_disk_entries 的去重键包含 id，磁盘副本被当成新条目追加。",
                      "current_count=%d stored_count=%d texts=%r" %
                      (dup_current, dup_stored, entry_texts[:8]))
    expect(report, S, "original_conversation_reopens_bound_project",
           session_project_saved and reopened and
           (controller.snapshot().get("project") or {}).get("project_id") == "imported_demo" and
           not dialog.project_chip.isHidden() and
           "外部导入作品" in dialog.project_label.text() and
           any("继续修改这个导入的插件" in str(t) for t in entry_texts),
           "saved=%s reopened=%s project=%r chip=%s entries=%r" %
           (session_project_saved, reopened, controller.snapshot().get("project"),
            not dialog.project_chip.isHidden(),
            [t for t in entry_texts if t][:4]))
    screenshot_report(ctx, S, "a09_original_conversation.png", dialog)
    # 6) Delete chat; project remains and is still findable; uninstalled works not in installed list.
    original_confirm = dialog._confirm
    dialog._confirm = lambda *_args, **_kwargs: True
    try:
        dialog._delete_session(dialog.current)
    finally:
        dialog._confirm = original_confirm
    pump(app, dialog, seconds=0.15)
    deleted = ctx.sessions.load(original_session_id) is None
    found_after_delete = host.handlers()["find_project"]({"name": "外部导入作品"})
    panel.refresh()
    installed_rows = [panel.table.item(r, 0).text() for r in range(panel.table.rowCount())
                      if panel.table.item(r, 0) is not None]
    expect(report, S, "deleting_chat_keeps_project_findable_and_not_installed",
           deleted and found_after_delete.get("status") == "found" and
           found_after_delete.get("selected") == "imported_demo" and
           host.store.get("imported_demo").complete is True and
           "imported_demo" not in installed_rows and
           "外部导入作品" not in installed_rows and installed_rows == [],
           "deleted=%s find=%r installed_rows=%r" %
           (deleted, {k: found_after_delete.get(k) for k in ("status", "selected")},
            installed_rows))
    try:
        image = screenshot_report(ctx, S, "a09_plugin_manager_import.png", settings)
    except Exception:
        pass
    try:
        settings.close()
        app.processEvents()
        window.settings_dialog = None
    except Exception:
        pass


# --------------------------------------------------------------------------- A10
def scenario_a10(ctx):
    S = "A10"
    ctx.report.scenario(S, "Install/update from card, trial vs next-start versions, discard, export .bsplugin, clean install, signing and rollback, restart-independent installed version")
    from PyQt5.QtWidgets import QFileDialog
    from bandscope.extensions.plugin_manager import InstallSource, PluginManager, install_package

    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    if not getattr(ctx, "a08_session_id", None) or not getattr(ctx, "a08_plugin_id", None):
        for name in ("install_from_card_versions", "update_install_bump_and_label",
                     "card_shows_trial_and_next_start_versions", "installed_list_and_continue_authoring",
                     "modify_discard_restores_installed", "export_package_contents_clean",
                     "exported_package_installs_in_clean_config",
                     "official_signing_flow_unchanged", "official_rollback_unchanged",
                     "restart_loads_installed_version"):
            report.skip(S, name, "requires A08 in the same run")
        return
    host = real_host(ctx)
    manager = window.plugin_session.manager if window.plugin_session is not None else None
    pid = str(ctx.a08_plugin_id)
    a08_sid = str(ctx.a08_session_id)
    if not choose_session_ui(ctx, a08_sid):
        report.check(S, "select_a08_session", False, "could not reopen A08 conversation")
        return
    pump(app, dialog, seconds=0.25)
    # Guard against a stale dialog/controller session pairing after earlier scenarios.
    if (dialog.current is None or dialog.current.id != a08_sid or
            controller.snapshot().get("session_id") != a08_sid):
        try:
            controller.select_session(a08_sid)
            stored_a08 = ctx.sessions.load(a08_sid)
            if stored_a08 is not None:
                dialog._activate_session(stored_a08)
        except Exception:
            pass
        pump(app, dialog, seconds=0.25)
    if not dialog.isVisible():
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()
        app.processEvents()
        pump(app, dialog, seconds=0.15)
    dialog._read_snapshot()
    flush_deferred_deletes(app)
    pump(app, dialog, seconds=0.1)
    session_synced = (dialog.current is not None and dialog.current.id == a08_sid and
                      controller.snapshot().get("session_id") == a08_sid and
                      not getattr(controller, "closed", False))
    card_id = "plugin-" + pid

    def refetch_card():
        flush_deferred_deletes(app)
        pump(app, dialog, seconds=0.05)
        found = card_widget(dialog, card_id)
        if found is None:
            found = find_card_widget(dialog, kind="plugin", card_id=card_id)
        return found

    def click_card_action(trigger):
        """Wrap controller.plugin_action to verify the card dispatch result synchronously."""
        calls = []
        original_plugin_action = controller.plugin_action

        def spy(card_id_arg, action):
            result = original_plugin_action(card_id_arg, action)
            calls.append({"card_id": card_id_arg, "action": action, "result": result})
            return result

        controller.plugin_action = spy
        try:
            trigger()
            pump(app, dialog, seconds=0.15)
        finally:
            controller.plugin_action = original_plugin_action
        return calls

    card = dialog._cards.get(card_id)
    widget = refetch_card()
    if card is None or widget is None:
        report.check(S, "select_a08_session", False,
                     "audit card missing for %s; cards=%r synced=%s" %
                     (card_id, sorted(dialog._cards), session_synced))
        return
    report.check(S, "select_a08_session",
                 session_synced and widget.install_button.isEnabled() and
                 "当前试用 v1.0.0" in widget.install_caption.text() and
                 "下次启动 v1.0.0" in widget.install_caption.text(),
                 "synced=%s status=%r buttons=%r caption=%r closed=%s" %
                 (session_synced, card.get("status"), button_texts(widget),
                  widget.install_caption.text(), getattr(controller, "closed", None)))
    registry_path = Path(manager.root) / "registry.json"

    # 1) Install from the card button. A card restored from history must be operable too.
    card = dialog._cards.get(card_id)
    widget = refetch_card()
    before_text = widget.install_button.text()
    before_caption = widget.install_caption.text()
    install_result = None
    if not isinstance(controller._plugin_records.get(card_id), dict):
        trial_calls = click_card_action(lambda: widget.install_button.click())
        trial_result = trial_calls[-1]["result"] if trial_calls else None
        trial_ok = isinstance(trial_result, dict) and trial_result.get("ok") is True
        report.check(S, "restored_plugin_card_action_from_history", trial_ok,
                     "result=%r controller._cards=%r plugin_records=%r" %
                     (trial_result, sorted(controller._cards), sorted(controller._plugin_records)))
        if trial_ok:
            install_result = trial_result
        else:
            report.defect(S, "重新打开历史会话后插件卡片操作返回 card_stale",
                          "1) 在插件制作会话热加载插件生成插件卡；2) 切换到其它会话或重新打开该会话；"
                          "3) 点击恢复出来的插件卡片按钮（例如「安装」）；controller.select_session 清空了 "
                          "_cards/_plugin_records，没有从历史卡片条目重建映射，controller.plugin_action 返回 "
                          "{'ok': False, 'error': 'card_stale'}；只有在会话里再发生一次带 project_id 的工具调用触发 "
                          "_update_plugin_card 后卡片操作才恢复。",
                          "result=%r controller._cards=%r controller._plugin_records=%r" %
                          (trial_result, sorted(controller._cards), sorted(controller._plugin_records)))
            transport.push(tool_reply("read_project_file", {"project_id": pid, "path": "entry.py"}))
            transport.push(answer("已读取工程入口文件并刷新插件卡。"))
            send_text(dialog, controller, "查看当前插件工程的入口文件", app)
            wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
            pump(app, dialog, seconds=0.2)
            widget = refetch_card() or widget
            before_text = widget.install_button.text()
            before_caption = widget.install_caption.text()
            install_calls = click_card_action(lambda: widget.install_button.click())
            install_result = install_calls[-1]["result"] if install_calls else None
    else:
        report.check(S, "restored_plugin_card_action_from_history", True, "plugin_records present")
        install_calls = click_card_action(lambda: widget.install_button.click())
        install_result = install_calls[-1]["result"] if install_calls else None
    ok = wait_until(app, dialog,
                    lambda: registry_path.is_file() and pid in (json.loads(registry_path.read_text(encoding="utf-8")).get("plugins") or {}),
                    timeout=15 if isinstance(install_result, dict) and install_result.get("ok") else 4)
    pump(app, dialog, seconds=0.25)
    reg = json.loads(registry_path.read_text(encoding="utf-8")) if registry_path.is_file() else {}
    entry = (reg.get("plugins") or {}).get(pid) or {}
    desired = entry.get("desired") or {}
    source = entry.get("source") or {}
    installed_content = Path(manager.root) / str(desired.get("path") or "")
    card_after = host.card_data(pid) or {}
    widget = refetch_card() or widget
    notice_install = last_notice_text(controller, "plugin_action")
    trial_after_install = host._trial_status(pid)
    install_action_ok = (isinstance(install_result, dict) and install_result.get("ok") is True and
                         install_result.get("action") == "install")
    run_checks(report, S, [
        ("install_from_card_versions",
         before_text == "安装" and "当前试用 v1.0.0" in before_caption and
         "下次启动 v1.0.0" in before_caption and install_action_ok and ok and
         desired.get("version") == "1.0.0" and source.get("kind") == "local" and
         installed_content.is_dir() and (installed_content / "plugin.json").is_file() and
         card_after.get("installed_version") == "1.0.0" and
         "已安装 v1.0.0" in widget.install_caption.text() and
         trial_after_install is not None and trial_after_install.state == "running" and
         trial_after_install.version == "1.0.0" and
         ("安装完成" in notice_install or "下次启动" in notice_install),
         "before=%r/%r action_result=%r after caption=%r desired=%r source=%r card_installed=%r trial=%r/%r notice=%r" %
         (before_text, before_caption,
          {k: (install_result or {}).get(k) for k in ("ok", "action", "version", "error_code", "message")},
          widget.install_caption.text(),
          {k: desired.get(k) for k in ("version", "path", "digest")}, source,
          card_after.get("installed_version"),
          trial_after_install.state if trial_after_install else None,
          trial_after_install.version if trial_after_install else None, notice_install)),
    ])
    screenshot_report(ctx, S, "a10_installed_card.png", widget)

    # 2) Modify then install again -> 更新安装 + automatic patch bump; capture trial vs next-start.
    def writer(path, content, request_id):
        def make(_body):
            try:
                baseline = host.store.digest(pid, path)
            except Exception:
                baseline = host.store.digest(pid)
            return tool_reply("write_project_file", {
                "project_id": pid, "path": path, "content": content,
                "baseline": baseline, "request_id": request_id})
        return make

    entry_v2b = plugin_entry(initial=45, tag="v2b")
    transport.push(writer("entry.py", entry_v2b, "a10-w-entry-1"))
    transport.push(answer("已把默认宽度改为 45 meV。"))
    send_text(dialog, controller, "把能窗默认宽度改成 45 meV 准备更新安装", app)
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=20)
    pump(app, dialog, seconds=0.2)
    widget = refetch_card() or widget
    update_label = widget.install_button.text()
    update_enabled = widget.install_button.isEnabled()
    update_caption = widget.install_caption.text()
    card_modified = host.card_data(pid) or {}
    expect(report, S, "update_install_label_before_click",
           done and card_modified.get("can_update") is True and update_label == "更新安装" and
           update_enabled,
           "label=%r enabled=%s can_update=%r caption=%r" %
           (update_label, update_enabled, card_modified.get("can_update"), update_caption))
    update_calls = click_card_action(lambda: widget.install_button.click())
    update_result = update_calls[-1]["result"] if update_calls else None
    ok = wait_until(app, dialog,
                    lambda: ((json.loads(registry_path.read_text(encoding="utf-8")).get("plugins") or {})
                             .get(pid) or {}).get("desired", {}).get("version") not in ("", "1.0.0"),
                    timeout=20 if isinstance(update_result, dict) and update_result.get("ok") else 4)
    pump(app, dialog, seconds=0.3)
    reg2 = json.loads(registry_path.read_text(encoding="utf-8"))
    entry2 = (reg2.get("plugins") or {}).get(pid) or {}
    desired2 = entry2.get("desired") or {}
    source2 = entry2.get("source") or {}
    new_version = str(desired2.get("version") or "")
    notice_update = last_notice_text(controller, "plugin_action")
    trial_now = host._trial_status(pid)
    card_now = host.card_data(pid) or {}
    widget = card_widget(dialog, card_id) or widget
    caption_now = widget.install_caption.text()
    manifest_now = host.store.get(pid).version
    report.check(S, "update_install_bump_and_label",
                 ok and isinstance(update_result, dict) and update_result.get("ok") is True and
                 update_result.get("label") == "更新安装" and
                 new_version == "1.0.1" and manifest_now == "1.0.1" and
                 source2.get("kind") == "local" and
                 card_now.get("installed_version") == "1.0.1" and
                 "更新安装" in notice_update and "自动提升补丁版本" in notice_update and
                 "1.0.0" in notice_update and "1.0.1" in notice_update,
                 "action=%r version=%r manifest=%r card_installed=%r source=%r notice=%r" %
                 ({k: (update_result or {}).get(k) for k in ("ok", "label", "version", "error_code")},
                  new_version, manifest_now, card_now.get("installed_version"), source2, notice_update))
    trial_version = trial_now.version if trial_now is not None else ""
    trial_state = trial_now.state if trial_now is not None else ""
    trial_caption_ok = (trial_state == "running" and trial_version == "1.0.0" and
                        "当前试用 v1.0.0" in caption_now and
                        ("下次启动 v%s" % new_version) in caption_now)
    report.check(S, "card_shows_trial_and_next_start_versions", trial_caption_ok,
                 "trial_state=%r trial_version=%r new_version=%r card_version=%r caption=%r" %
                 (trial_state, trial_version, new_version, card_now.get("version"), caption_now))
    if not trial_caption_ok:
        report.defect(S, "更新安装后插件卡片的当前试用版本与下次启动版本显示不准确",
                      "1) 首次从卡片安装 v1.0.0，当前窗口试用仍为 v1.0.0；"
                      "2) 修改工程内容后点击「更新安装」，工程/安装版本自动升到 v1.0.1，"
                      "但当前窗口试用实例仍是 v1.0.0（host._trial_status().version == '1.0.0'）；"
                      "3) 插件卡片说明仍把工程版本当作试用版本显示：%r；"
                      "插件卡数据缺少独立的 trial_version，无法区分当前试用与下次启动版本。" % caption_now,
                      "trial=%r/%r card_version=%r installed=%r caption=%r" %
                      (trial_state, trial_version, card_now.get("version"),
                       card_now.get("installed_version"), caption_now))
    screenshot_report(ctx, S, "a10_update_install_card.png", widget)

    # 3) Installed list + continue authoring from the installed panel (before modifying project again).
    settings = window.open_settings()
    panel = window.open_plugin_manager()
    pump(app, None, seconds=0.2)
    panel.refresh()
    row = panel._row_for_plugin(pid)
    rows = [panel.table.item(r, 0).text() for r in range(panel.table.rowCount())
            if panel.table.item(r, 0) is not None]
    continue_btn = panel._action_button(pid, "continue_authoring")
    open_loc_btn = panel._action_button(pid, "open_location")
    open_src_btn = panel._action_button(pid, "open_source")
    screenshot_report(ctx, S, "a10_plugin_manager_installed.png", settings)
    action_ok = continue_btn is not None
    if continue_btn is not None:
        continue_btn.click()
        pump(app, dialog, seconds=0.2)
    snap_after = controller.snapshot()
    installed_list_ok = (
        row >= 0 and len(rows) == 1 and rows[0].startswith("能窗积分演示") and
        "imported_demo" not in rows and "外部导入作品" not in rows and
        open_loc_btn is not None and open_loc_btn.isEnabled() and
        open_src_btn is not None and action_ok and
        snap_after.get("work_mode") == "authoring" and
        (snap_after.get("project") or {}).get("project_id") == pid and
        (snap_after.get("project") or {}).get("name") == ctx.a08_plugin_name
    )
    report.check(S, "installed_list_and_continue_authoring", installed_list_ok,
                 "row=%r rows=%r continue=%r open_loc=%r open_src=%r work_mode=%r project=%r" %
                 (row, rows, action_ok, open_loc_btn is not None, open_src_btn is not None,
                  snap_after.get("work_mode"), snap_after.get("project")))
    if not installed_list_ok:
        report.defect(S, "试用中安装后插件管理「已安装」列表不显示该插件且没有「继续修改」入口",
                      "1) 在 Agent 插件制作中热加载工程并保持试用；2) 点击插件卡「安装」或「更新安装」，"
                      "登记表 registry.json 已写入 desired 版本与本地来源；3) 打开 设置→应用管理→插件管理："
                      "已安装表格为空，因为本次窗口的 PluginRecord.origin 仍为 'sandbox'，"
                      "PluginManagerPanel.refresh 只保留 origin=='installed' 的记录；"
                      "_sync_sandbox_trial_record 只更新版本/路径/摘要，不把已安装的 sandbox 记录转为正式安装记录。",
                      "rows=%r plugin_manager_record_origin=%r registry_desired=%r" %
                      (rows, getattr(manager.record(pid), "origin", None) if manager.record(pid) else None,
                       desired2.get("version")))
    try:
        settings.close()
        app.processEvents()
        window.settings_dialog = None
    except Exception:
        pass

    # 4) Modify source again, then end trial/discard -> installed version restored, source preserved.
    installed_before_discard = str(desired2.get("version") or "")
    registry_before_discard = registry_path.read_bytes()
    entry_v3 = plugin_entry(initial=60, tag="trial3")
    transport.push(writer("entry.py", entry_v3, "a10-w-entry-2"))
    transport.push(answer("已把试用源码改为 60 meV，但尚未安装。"))
    send_text(dialog, controller, "把试用版本改成 60 meV，这次先不安装", app)
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=20)
    pump(app, dialog, seconds=0.2)
    widget = refetch_card() or widget
    end_action = widget.menu_actions.get("end_trial")
    end_enabled = bool(end_action is not None and end_action.isEnabled())
    end_calls = click_card_action(lambda: end_action.trigger()) if end_action is not None else []
    end_result = end_calls[-1]["result"] if end_calls else None
    pump(app, dialog, seconds=0.2)
    ended = wait_until(app, dialog, lambda: host._trial_status(pid).state == "idle", timeout=20)
    pump(app, dialog, seconds=0.25)
    status_after = host._trial_status(pid)
    record_after = manager.record(pid) if manager is not None else None
    state_after_discard = plugin_panel_state(window)
    source_entry_now = host.store.read(pid, "entry.py")
    notice_end = last_notice_text(controller, "plugin_action")
    discard_ok = (
        done and end_enabled and ended and status_after is not None and status_after.state == "idle" and
        record_after is not None and record_after.ready and
        str(getattr(record_after, "running_version", "") or getattr(record_after.manifest, "version", "")) ==
        installed_before_discard and
        state_after_discard is not None and state_after_discard["count"] == 1 and
        state_after_discard["value"] == 45 and "v2b" in state_after_discard["text"] and
        "INITIAL = 60" in source_entry_now and "trial3" in source_entry_now and
        registry_path.read_bytes() == registry_before_discard and
        ("结束试用" in notice_end or "恢复" in notice_end or "已结束" in notice_end)
    )
    report.check(S, "modify_discard_restores_installed",
                 discard_ok and isinstance(end_result, dict) and end_result.get("ok") is True,
                 "end_action=%r ended=%s end_enabled=%s status=%r record_ready=%r running=%r panel=%r source_now=%r registry_same=%s notice=%r" %
                 ({k: (end_result or {}).get(k) for k in ("ok", "status", "trial_state", "error_code", "source_preserved")},
                  ended, end_enabled, status_after.state if status_after else None,
                  bool(record_after.ready) if record_after else None,
                  str(getattr(record_after, "running_version", "") or
                      getattr(getattr(record_after, "manifest", None), "version", "")) if record_after else None,
                  state_after_discard, source_entry_now[:80],
                  registry_path.read_bytes() == registry_before_discard, notice_end))
    if not discard_ok:
        report.defect(S, "安装后修改源码并结束试用，当前窗口未恢复已安装版本且运行实例消失",
                      "1) 试用中从插件卡安装 v1.0.0 并再次「更新安装」到 v1.0.1（登记表 desired=1.0.1）；"
                      "2) 继续修改源码到 v3 但不安装；3) 打开插件卡更多菜单点击「结束试用」；"
                      "4) TrialManager.end 卸载 sandbox 记录，但记录 origin 仍是 sandbox 且没有可恢复安装快照，"
                      "plugin_session.manager.record(pid) 变为 None，3D 页插件面板消失，没有恢复已安装的 v1.0.1；"
                      "源码与登记表虽保留，但当前窗口不能继续使用正式安装版本，需重启才能加载。",
                      "status_after=%r record_after=%r panel=%r registry_desired=%r" %
                      (status_after.state if status_after else None,
                       bool(record_after) if record_after else record_after,
                       state_after_discard, desired2.get("version")))

    # 5) Export .bsplugin from the card and verify package content + clean installation.
    exported = ctx.tmp_root / "exports" / "BandScope-energy_window_demo.bsplugin"
    exported.parent.mkdir(parents=True, exist_ok=True)
    widget = refetch_card() or widget
    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(exported), "")):
        export_calls = click_card_action(lambda: widget.export_button.click())
    export_result = export_calls[-1]["result"] if export_calls else None
    pump(app, dialog, seconds=0.25)
    exists = wait_until(app, dialog, lambda: exported.is_file() and exported.stat().st_size > 0,
                        timeout=15 if isinstance(export_result, dict) and export_result.get("ok") else 4)
    pump(app, dialog, seconds=0.2)
    notice_export = last_notice_text(controller, "plugin_action")
    names = []
    texts = {}
    manifest_version = ""
    try:
        with zipfile.ZipFile(exported, "r") as archive:
            names = sorted(archive.namelist())
            for name in names:
                if name.endswith("/"):
                    continue
                raw = archive.read(name)
                try:
                    texts[name] = raw.decode("utf-8")
                except UnicodeDecodeError:
                    texts[name] = ""
            manifest_payload = json.loads(texts.get("plugin.json", "{}") or "{}")
            manifest_version = str(manifest_payload.get("version") or "")
    except Exception as exc:
        names = []
        manifest_version = ""
    joined = "\n".join(texts.values())
    forbidden_fragments = [
        str(ctx.sandbox_root), str(Path(os.environ.get("LOCALAPPDATA") or "___no_appdata___")),
        ".local", "WSe2", "sk-", "Bearer ", "session_id", "messages", "conversation",
        "access_token", "api_key",
    ]
    import re as _re
    abs_path_hit = bool(_re.search(r"[A-Za-z]:[\\/]", joined)) or "\\\\" in joined
    name_bad = any(part.lower() in ("sessions", "session", "conversations", "agent")
                   or name.lower().endswith((".npz", ".bsplugin", ".sqlite", ".db"))
                   for name in names for part in name.split("/"))
    leaked = [frag for frag in forbidden_fragments if frag and frag in joined]
    export_clean = (exists and names and manifest_version == str(host.store.get(pid).version) and
                    manifest_version != installed_before_discard and
                    "plugin.json" in names and "entry.py" in names and
                    "INITIAL = 60" in texts.get("entry.py", "") and
                    "trial3" in texts.get("entry.py", "") and
                    not abs_path_hit and not name_bad and not leaked)
    report.check(S, "export_package_contents_clean",
                 export_clean,
                 "exists=%s version=%r names=%r abs_path=%s name_bad=%s leaked=%r notice=%r" %
                 (exists, manifest_version, names, abs_path_hit, name_bad, leaked, notice_export))
    clean_root = ctx.tmp_root / "clean_extensions"
    clean_ok = False
    clean_detail = ""
    try:
        outcome = install_package(exported, root=clean_root,
                                  source=InstallSource(kind="local", accepted_unverified=True))
        clean_manager = PluginManager(root=clean_root)
        try:
            clean_manager.startup()
            clean_rec = clean_manager.record(pid)
            clean_entry = (Path(clean_root) / "installed" / pid / str(outcome.manifest.version))
            clean_files = list(clean_entry.rglob("entry.py")) if clean_entry.is_dir() else []
            source_text = clean_files[0].read_text(encoding="utf-8") if clean_files else ""
            clean_ok = (clean_rec is not None and clean_rec.ready and
                        clean_rec.origin == "installed" and
                        str(clean_rec.running_version or clean_rec.version or "") == str(outcome.manifest.version) and
                        "INITIAL = 60" in source_text and "trial3" in source_text)
            clean_detail = ("ready=%r origin=%r running=%r version=%r" %
                            (bool(clean_rec.ready) if clean_rec else None,
                             getattr(clean_rec, "origin", None) if clean_rec else None,
                             getattr(clean_rec, "running_version", None) if clean_rec else None,
                             str(outcome.manifest.version)))
        finally:
            clean_manager.shutdown()
    except Exception as exc:
        clean_detail = "%s: %s" % (type(exc).__name__, exc)
    report.check(S, "exported_package_installs_in_clean_config", clean_ok,
                 "manifest_version=%r %s" % (manifest_version, clean_detail))

    # 6) Official signing flow and rollback remain unchanged.
    release_script = REPO_ROOT / "scripts" / "validation" / "verify_plugin_release_flow.py"
    release = subprocess.run([sys.executable, str(release_script)],
                             capture_output=True, text=True, encoding="utf-8", errors="replace",
                             timeout=150)
    report.check(S, "official_signing_flow_unchanged",
                 release.returncode == 0 and "全部通过" in (release.stdout or ""),
                 "returncode=%s tail=%r" %
                 (release.returncode, (release.stdout or "")[-200:]))
    rollback_root = ctx.tmp_root / "rollback_extensions"
    rollback_ok = False
    rollback_detail = ""
    try:
        from tests.support.plugins import make_plugin_archive, manifest_payload
        rid = "rollback_validation"
        staging = ctx.tmp_root / "rollback_pkgs"
        good = make_plugin_archive(staging / "good.bsplugin",
                                   manifest=manifest_payload(rid, version="1.0.0"))
        broken = make_plugin_archive(staging / "broken.bsplugin",
                                     manifest=manifest_payload(rid, version="1.1.0"),
                                     entry_source="raise RuntimeError('boom')\n")
        install_package(good, root=rollback_root,
                        source=InstallSource(kind="local", accepted_unverified=True))
        m1 = PluginManager(root=rollback_root)
        try:
            m1.startup()
            r1 = m1.record(rid)
            first_ready = bool(r1 is not None and r1.ready)
            m1.mark_healthy(rid)
        finally:
            m1.shutdown()
        install_package(broken, root=rollback_root,
                        source=InstallSource(kind="local", accepted_unverified=True))
        m2 = PluginManager(root=rollback_root)
        try:
            m2.startup()
            r2 = m2.record(rid)
            failed_ok = (r2 is not None and not r2.ready and "boom" in str(r2.load_error) and
                         str(getattr(r2, "last_good_version", "")) == "1.0.0")
            m2.request_restore(rid)
        finally:
            m2.shutdown()
        m3 = PluginManager(root=rollback_root)
        try:
            m3.startup()
            r3 = m3.record(rid)
            rollback_ok = (first_ready and failed_ok and r3 is not None and r3.ready and
                           str(getattr(r3, "running_version", "") or getattr(r3.manifest, "version", "")) ==
                           "1.0.0")
            rollback_detail = ("first=%s failed_ok=%s restored_ready=%s running=%r" %
                               (first_ready, failed_ok, bool(r3.ready) if r3 else None,
                                getattr(r3, "running_version", None) if r3 else None))
        finally:
            m3.shutdown()
    except Exception as exc:
        rollback_detail = "%s: %s" % (type(exc).__name__, exc)
    report.check(S, "official_rollback_unchanged", rollback_ok, rollback_detail)

    # 7) Restart-independent installed version: close the real window, then a fresh PluginManager loads
    #    the installed version from the extension root (source trial is not auto-loaded).
    ext_root = Path(manager.root)
    final_installed = installed_before_discard
    safe_cleanup_window(ctx.window, app)
    ctx.window = None
    pump(app, None, seconds=0.3)
    restart_ok = False
    restart_detail = ""
    try:
        fresh_manager = PluginManager(root=ext_root)
        try:
            fresh_manager.startup()
            rec = fresh_manager.record(pid)
            source_fs = (ext_root / "installed" / pid / final_installed)
            restart_ok = (rec is not None and rec.ready and rec.origin == "installed" and
                          str(getattr(rec, "running_version", "") or
                              getattr(rec.manifest, "version", "")) == final_installed and
                          source_fs.is_dir())
            restart_detail = ("ready=%r origin=%r running=%r expected=%r" %
                              (bool(rec.ready) if rec else None,
                               getattr(rec, "origin", None) if rec else None,
                               getattr(rec, "running_version", None) if rec else None,
                               final_installed))
        finally:
            fresh_manager.shutdown()
    except Exception as exc:
        restart_detail = "%s: %s" % (type(exc).__name__, exc)
    report.check(S, "restart_loads_installed_version", restart_ok, restart_detail)
    # Reopen the real window for remaining scenarios.
    reopen_window(ctx)


# --------------------------------------------------------------------------- A13
def scenario_a13(ctx):
    S = "A13"
    ctx.report.scenario(S, "MCP pairing scope and policy isolation; chat-only mode has no workspace tools")
    dialog, controller, app, report = ctx.dialog, ctx.controller, ctx.app, ctx.report
    transport, window = ctx.transport, ctx.window
    sid, pid = current_target(ctx)
    from bandscope.agent.tools import (AUTHORING_TOOLS, INTERACTION_TOOLS, PLUGIN_ACTION_TOOLS,
                                       toolset)
    from bandscope.agent.mcp import Protocol

    export_dir = ctx.tmp_root / "a13_export"
    export_dir.mkdir(parents=True, exist_ok=True)
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis",
                                    sources=[sid])
    controller.set_directory(str(export_dir))
    pump(app, dialog, seconds=0.1)
    grant = controller.pair_mcp("validation-client")
    offered = set(grant.available())
    analysis_allowed = set(toolset("analysis")) - set(INTERACTION_TOOLS)
    forbidden = set(AUTHORING_TOOLS) | {"run_oneshot_code"} | set(INTERACTION_TOOLS)
    run_checks(report, S, [
        ("mcp_pairing_exposes_analysis_and_plugin_actions_only",
         bool(offered) and offered <= analysis_allowed and not (offered & forbidden) and
         {"get_workspace", "observe_plot", "export_1d", "list_plugin_actions",
          "describe_plugin_action", "run_plugin_action"} <= offered,
         "offered=%r forbidden_present=%r" %
         (sorted(offered), sorted(offered & forbidden))),
    ])
    protocol = Protocol(lambda _client: grant, lambda *args, **kwargs: None)
    protocol.receive({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"clientInfo": {"name": "validation"}}})
    protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
    listed = protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = {tool["name"] for tool in (listed.get("result") or {}).get("tools", [])}
    expect(report, S, "mcp_protocol_tools_list_matches_scope",
           names == offered and not (names & forbidden),
           "tools_list=%r" % sorted(names))
    # raise the window policy; the paired client keeps its original level and still confirms.
    set_policy_ui(dialog, controller, "always", app)
    raised_window = controller.snapshot().get("policy")
    paired_policy = grant.policy
    host = real_host(ctx)
    original_run = host.run_plugin_action
    mcp_runs = []

    def spy_run(args):
        mcp_runs.append(dict(args))
        return original_run(args)

    host.run_plugin_action = spy_run
    try:
        modal = schedule_modal_click(app, ("否", "No", "拒绝"))
        reply = protocol.receive({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "run_plugin_action",
                                             "arguments": {
                                                 "action_id": "plugin:energy_window_demo:run",
                                                 "source_id": sid, "page_id": pid,
                                                 "params": {}, "request_id": "mcp-a13"}}})
        try:
            data = json.loads(reply["result"]["content"][0]["text"])
        except Exception:
            data = {}
        fresh_grant = controller.pair_mcp("fresh-client")
        expect(report, S, "mcp_paired_client_does_not_inherit_raised_level",
               raised_window == "always" and paired_policy == "auto" and
               data.get("ok") is False and data.get("error_code") == "declined" and
               not mcp_runs and fresh_grant.policy == "always" and modal["clicked"],
               "window=%r paired=%r fresh=%r data=%r runs=%d modal=%r" %
               (raised_window, paired_policy, fresh_grant.policy,
                {k: data.get(k) for k in ("ok", "error_code")}, len(mcp_runs),
                {"clicked": modal["clicked"], "seen": modal["seen"]}))
    finally:
        host.run_plugin_action = original_run
    # chat-only mode: only interaction tools, no workspace/authoring/plugin tools.
    dialog, controller = fresh_flow(ctx, policy="auto", builtin=None, work_mode="analysis",
                                    sources=[sid])
    ctx.config.chat_only = True
    bodies_before = len(transport.bodies)
    transport.push(answer("仅基于对话内容的回答。"))
    send_text(dialog, controller, "只讨论思路，不访问工作区", app)
    done = wait_until(app, dialog, lambda: controller.snapshot().get("state") == "done", timeout=15)
    bodies = transport.bodies[bodies_before:]
    chat_tools = ({t.get("function", {}).get("name") for t in bodies[0].get("tools", [])}
                  if bodies else set())
    workspace_names = {"get_workspace", "describe_page", "measure", "preview", "commit_result",
                       "manage_view", "create_result", "inspect_controls", "operate_control",
                       "run_selection_edc", "export_1d", "export_map", "observe_plot",
                       "list_plugin_actions", "describe_plugin_action", "run_plugin_action",
                       "query_plugin_api", "write_project_file", "load_project",
                       "reload_project", "run_oneshot_code"}
    expect(report, S, "chat_only_mode_has_no_workspace_tools",
           done and chat_tools == set(INTERACTION_TOOLS) and
           not (chat_tools & workspace_names),
           "tools=%r done=%s state=%r" % (sorted(chat_tools), done,
                                          controller.snapshot().get("state")))
    ctx.config.chat_only = False


def scenario_parallel(ctx):
    """Stage 7 parallel-session real-window acceptance (delegated to its helper module)."""
    from scripts.validation._agent_parallel_window import run_parallel_scenario
    ctx.parallel_helpers = {
        "make_window": make_window,
        "load_sources_into": load_sources_into,
        "make_config": make_config,
    }
    return run_parallel_scenario(ctx, QUESTION_ARGS)


# ==== MORE SCENARIOS BELOW ====

SCENARIOS = [
    ("A01", scenario_a01),
    ("Cards", scenario_cards),
    ("A03", scenario_a03),
    ("A05", scenario_a05),
    ("A06", scenario_a06),
    ("A07", scenario_a07),
    ("A08", scenario_a08),
    ("A09", scenario_a09),
    ("A10", scenario_a10),
    ("A13", scenario_a13),
    ("Parallel", scenario_parallel),
]


def main():
    args = parse_args()
    if args._skill_save_probe:
        return run_skill_save_probe(args)
    sandbox_root, verdict_origin = isolate_for_script(args)
    from PyQt5.QtWidgets import QApplication, QLabel, QPushButton, QAbstractButton
    from PyQt5.QtCore import QTimer, Qt
    from bandscope.app_metadata import APP_VERSION
    from scripts.validation._agent_dual_mode_support import (
        Report, ScriptedTransport, answer, tool_reply, batch_reply,
        pump, wait_until, make_agent, close_agent, new_session, send_text,
        set_policy_ui, set_work_mode_ui, toggle_source_ui, set_builtin_ui,
        wait_state, wait_card, latest_card_from_dialog, card_widget, current_entries,
        entries_of, notices, notice_codes, text_of_labels, button_texts, scroll_to_card,
        schedule_modal_click, plugin_manifest, plugin_entry, selftest_files,
        external_plugin_files, write_tree_files, snapshot_tree,
    )

    app = QApplication.instance() or QApplication(sys.argv)
    report = Report(args.output_dir, data_path=args.data)
    ctx = SimpleNamespace(
        args=args, app=app, report=report, tmp_root=sandbox_root,
        sandbox_root=sandbox_root, verdict_origin=verdict_origin,
        answer=answer, tool_reply=tool_reply, batch_reply=batch_reply,
        pump=pump, wait_until=wait_until, new_session=new_session, send_text=send_text,
        make_agent=make_agent, set_policy_ui=set_policy_ui,
        set_work_mode_ui=set_work_mode_ui, toggle_source_ui=toggle_source_ui,
        set_builtin_ui=set_builtin_ui, wait_state=wait_state, wait_card=wait_card,
        latest_card_from_dialog=latest_card_from_dialog, card_widget=card_widget,
        current_entries=current_entries, entries_of=entries_of, notices=notices,
        notice_codes=notice_codes, text_of_labels=text_of_labels,
        button_texts=button_texts, scroll_to_card=scroll_to_card,
        schedule_modal_click=schedule_modal_click, write_tree_files=write_tree_files,
        snapshot_tree=snapshot_tree, plugin_manifest=plugin_manifest,
        plugin_entry=plugin_entry, selftest_files=selftest_files,
        external_plugin_files=external_plugin_files,
    )
    report.environment = {
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "qt_platform": os.environ.get("QT_QPA_PLATFORM", ""),
        "app_version": APP_VERSION,
        "frozen": bool(getattr(sys, "frozen", False)),
        "transport": "ScriptedTransport (offline double passed per session via AgentSessionHost.transport_factory / TaskController(transport=...))",
        "model_list_offline_cache_prefilled": True,
        "network": "none",
        "sandbox_root": str(sandbox_root),
        "env_overrides": {
            "BANDSCOPE_EXTENSION_ROOT": os.environ.get("BANDSCOPE_EXTENSION_ROOT", ""),
            "BANDSCOPE_AGENT_HOME": os.environ.get("BANDSCOPE_AGENT_HOME", ""),
            "BANDSCOPE_PROJECT_ROOT": os.environ.get("BANDSCOPE_PROJECT_ROOT", ""),
            "BANDSCOPE_PERSONAL_ROOT": os.environ.get("BANDSCOPE_PERSONAL_ROOT", ""),
            "BANDSCOPE_ISOLATION_VERDICT": os.environ.get("BANDSCOPE_ISOLATION_VERDICT", ""),
            "verdict_origin": verdict_origin,
        },
        "data_local_only": True,
        "human_visual_review": False,
    }
    report.limitation("Automated operation, numeric assertions and screenshots are not human visual review.")
    report.limitation("Model behavior is exercised only through the scripted offline transport; no real model call was made.")
    report.limitation("AgentConfig.models is pre-populated in the sandbox so AgentDialog never issues a model-list network request.")

    try:
        setup_harness(ctx)
    except Exception:
        traceback.print_exc()
        report.check("Setup", "harness_startup", False, traceback.format_exc()[-2500:])
        path, summary = report.write()
        print("REPORT", path)
        return 1

    wanted = set(args.scenario or [name for name, _fn in SCENARIOS])
    scenario_map = {name: fn for name, fn in SCENARIOS}
    unknown = wanted - set(scenario_map)
    if unknown:
        print("Unknown scenario(s):", sorted(unknown), flush=True)

    for name, fn in SCENARIOS:
        if name not in wanted:
            continue
        print("\n=== scenario %s ===" % name, flush=True)
        try:
            fn(ctx)
        except Exception:
            traceback.print_exc()
            report.check(name, name + ".exception", False, traceback.format_exc()[-2500:])
            try:
                ctx.app.processEvents()
            except Exception:
                pass
        # Collect unreachable Qt/Python cycles (old dialogs, controllers, surfaces)
        # while the scenario's window state is still intact; leaving them to an
        # automatic generation-2 collection during a later scenario can run stale
        # finalizers at an unpredictable point.
        try:
            gc.collect()
        except Exception:
            pass

    # Ensure Cards has a recorded plugin-card check when A08 did not run in this invocation.
    cards_checks = [c["name"] for c in report.checks if c["scenario"] == "Cards"]
    if "Cards" in wanted and not any(name.startswith("plugin_card.") for name in cards_checks):
        if "A08" not in wanted:
            report.skip("Cards", "plugin_card.via_A08", "A08 was not selected in this run")
        else:
            report.skip("Cards", "plugin_card.via_A08", "A08 did not produce a plugin card")

    # final summary + write report
    try:
        if ctx.dialog is not None:
            close_agent(ctx.dialog, app)
        safe_cleanup_window(ctx.window, app)
    except Exception:
        pass
    path, summary = report.write(extra={"scenario_summary": report.summarize()})
    print("\nREPORT", path, flush=True)
    for key, value in summary.items():
        print("  %-6s %-10s passed=%s failed=%s skipped=%s" %
              (key, value["status"], value["executed_checks"] - len(value["failed_checks"]),
               value["failed_checks"], [item["name"] for item in value["not_executed"]]), flush=True)
    if report.defects:
        print("DEFECTS:", len(report.defects), flush=True)
        for item in report.defects:
            print("  - [%s] %s" % (item["scenario"], item["title"]), flush=True)
    failed = any(not value["passed"] and value["executed"] for value in summary.values())
    failed = failed or bool(report.defects)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
