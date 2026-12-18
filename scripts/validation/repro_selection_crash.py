# -*- coding: utf-8 -*-
r"""复现「点开框选工具直接卡退」并把崩溃证据落盘（计划第 1 步）。

本脚本只读业务代码：启动真实窗口、加载数据、在工具条上点击框选按钮，然后把逐步标记、
未捕获的 Python 异常栈（sys.excepthook / threading.excepthook）、原生崩溃栈（faulthandler，
含 SIGABRT）以及操作系统级的 stderr 全部写进 .local/logs/selection_crash_<时间>.log。

用法（必须用仓库 .venv 的解释器；数据默认取 .local/data/WSe2_step.npz）::

    .\.venv\Scripts\python.exe scripts\validation\repro_selection_crash.py --stage 2d
    .\.venv\Scripts\python.exe scripts\validation\repro_selection_crash.py --stage 3d

判定：进程被 qFatal 中止 → 退出码非 0，日志里最后一条 STAGE 标记之后就是抛出点；
卡死 → 外层超时，日志最后一条标记即停住的位置；正常 → 退出码 0 且末尾有 survived=True。
"""
from __future__ import annotations

import argparse
import faulthandler
import os
import sys
import threading
import time
import traceback
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PARITY_DIR = SCRIPT_DIR / "parity"
DEFAULT_TREE = SCRIPT_DIR.parents[1]
DEFAULT_DATA = DEFAULT_TREE / ".local" / "data" / "WSe2_step.npz"
DEFAULT_OUT = DEFAULT_TREE / ".local" / "outputs" / "selection_repro"

if str(PARITY_DIR) not in sys.path:
    sys.path.insert(0, str(PARITY_DIR))
try:
    import _parity_common as common
except Exception:  # pragma: no cover
    from scripts.validation.parity import _parity_common as common  # type: ignore


class _StepLog:
    """逐步标记：既落盘（证据）也回显到 stdout（外层观察）。"""

    def __init__(self, handle) -> None:
        self._handle = handle

    def __call__(self, message: str, *args) -> None:
        text = (message % args) if args else str(message)
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), text)
        try:
            self._handle.write(line + "\n")
            self._handle.flush()
        except Exception:
            pass
        try:
            sys.__stdout__.write(line + "\n")
            sys.__stdout__.flush()
        except Exception:
            pass


def _install_excepthooks(step: _StepLog) -> None:
    original = sys.excepthook

    def _hook(exc_type, exc_value, exc_tb):
        try:
            text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb)).rstrip()
            step("UNCAUGHT EXCEPTION (sys.excepthook):\n%s", text)
        except Exception:
            pass
        try:
            original(exc_type, exc_value, exc_tb)
        except Exception:
            pass

    sys.excepthook = _hook

    def _thread_hook(args):
        try:
            text = "".join(
                traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback)
            ).rstrip()
            step("UNCAUGHT THREAD EXCEPTION:\n%s", text)
        except Exception:
            pass
        try:
            threading.__excepthook__(args)
        except Exception:
            pass

    threading.excepthook = _thread_hook


def _panel_facts(window, step: _StepLog, tag: str) -> None:
    for name in ("floating_toolbar_overlay", "floating_selection_panel"):
        panel = getattr(window, name, None)
        if panel is None:
            step("STAGE %s panel %s = None", tag, name)
            continue
        try:
            step(
                "STAGE %s panel %s visible=%s hidden=%s geometry=%s",
                tag,
                name,
                panel.isVisible(),
                panel.isHidden(),
                (panel.geometry().x(), panel.geometry().y(), panel.width(), panel.height()),
            )
        except Exception as exc:  # noqa: BLE001
            step("STAGE %s panel %s 读取失败: %r", tag, name, exc)
    panel = getattr(window, "floating_selection_panel", None)
    for attr in ("_target_widget", "_anchor_widget"):
        widget = getattr(panel, attr, None) if panel is not None else None
        if widget is None:
            step("STAGE %s selection panel %s = None", tag, attr)
            continue
        try:
            origin = widget.mapToGlobal(widget.rect().topLeft())
            step(
                "STAGE %s selection panel %s = %s visible=%s global=(%d, %d) size=%dx%d",
                tag,
                attr,
                widget.__class__.__name__,
                widget.isVisible(),
                origin.x(),
                origin.y(),
                widget.width(),
                widget.height(),
            )
        except Exception as exc:  # noqa: BLE001
            step("STAGE %s selection panel %s 读取失败: %r", tag, attr, exc)


def _view_facts(ctx, step: _StepLog, tag: str) -> None:
    try:
        view = ctx.workspace.active_view()
    except Exception as exc:  # noqa: BLE001
        step("STAGE %s active_view 读取失败: %r", tag, exc)
        return
    if view is None:
        step("STAGE %s active_view = None", tag)
        return
    step(
        "STAGE %s active_view id=%s kind=%s page_id=%s",
        tag,
        getattr(view, "view_id", ""),
        getattr(view, "view_kind", ""),
        getattr(view, "page_id", ""),
    )


def _click_selection(ctx, ops, step: _StepLog, tag: str, pump_seconds: float) -> bool:
    """点击工具条上的框选按钮并记录前后状态；返回是否点击成功。"""
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QAbstractButton

    step("STAGE %s BEGIN click selection button", tag)
    _view_facts(ctx, step, tag)
    _panel_facts(ctx.window, step, tag + "/before")
    button = ops.find_one(ctx.window, "crop_selection_selection_button", QAbstractButton)
    if button is None:
        step("STAGE %s 找不到框选按钮 crop_selection_selection_button", tag)
        return False
    try:
        step(
            "STAGE %s button visible=%s enabled=%s checked=%s size=%dx%d",
            tag,
            button.isVisible(),
            button.isEnabled(),
            button.isChecked(),
            button.width(),
            button.height(),
        )
    except Exception as exc:  # noqa: BLE001
        step("STAGE %s 按钮状态读取失败: %r", tag, exc)
        return False
    if not button.isVisible():
        # 真实使用时工具条已自动显示；这里只补一次同步以便点击，并在日志里标明。
        step("STAGE %s 按钮不可见：调用 sync_floating_toolbar 兜底", tag)
        ops.sync_floating_toolbar(ctx)
        ops.pump_events(ctx.app, 0.2)
        step("STAGE %s 兜底后 visible=%s", tag, button.isVisible())
    step("STAGE %s DISPATCH QTest.mouseClick", tag)
    from PyQt5.QtTest import QTest

    QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
    step("STAGE %s CLICK RETURNED", tag)
    ops.pump_events(ctx.app, float(pump_seconds))
    step("STAGE %s PUMPED %.2fs", tag, float(pump_seconds))
    try:
        step("STAGE %s after click checked=%s", tag, button.isChecked())
    except Exception as exc:  # noqa: BLE001
        step("STAGE %s 点击后读取按钮失败: %r", tag, exc)
    _panel_facts(ctx.window, step, tag + "/after")
    try:
        entries = ops.selection_entries(ctx)
        step("STAGE %s selection entries=%d", tag, len(entries))
    except Exception as exc:  # noqa: BLE001
        step("STAGE %s 读取框选条目失败: %r", tag, exc)
    try:
        shot = ctx.out_dir / ("%s_%s.png" % (time.strftime("%Y%m%d-%H%M%S"), tag))
        pix = ctx.window.grab()
        if pix is not None and not pix.isNull() and pix.save(str(shot)):
            step("STAGE %s screenshot=%s", tag, shot)
        else:
            step("STAGE %s 截图失败（window.grab 为空）", tag)
    except Exception as exc:  # noqa: BLE001
        step("STAGE %s 截图异常: %r", tag, exc)
    for name in ("floating_toolbar_overlay", "floating_selection_panel"):
        panel = getattr(ctx.window, name, None)
        if panel is None:
            continue
        try:
            pix = panel.grab()
            path = ctx.out_dir / ("%s_%s_%s.png" % (time.strftime("%Y%m%d-%H%M%S"), tag, name))
            if pix is not None and not pix.isNull() and pix.save(str(path)):
                step("STAGE %s panel shot %s=%s", tag, name, path)
            else:
                step("STAGE %s panel shot %s 失败（grab 为空）", tag, name)
        except Exception as exc:  # noqa: BLE001
            step("STAGE %s panel shot %s 异常: %r", tag, name, exc)
    step("STAGE %s END click selection button", tag)
    return True


def _panel_stage(ctx, ops, step: _StepLog) -> None:
    """框选次栏实窗验收：三项按钮、顺序、E 出结果页、新增范围与收起。"""
    from PyQt5.QtCore import Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QAbstractButton

    step("STAGE panel setup: 加载数据并创建 XY 切片页")
    page = ops.ensure_slice_page(ctx, "XY")
    step("STAGE panel setup done page_id=%s", getattr(page, "page_id", ""))
    ops.sync_floating_toolbar(ctx)
    ops.pump_events(ctx.app, 0.3)
    toolbar_host = ops.slot_host(ctx, "canvas.floating_toolbar")
    step("STAGE panel toolbar order=%s", list(toolbar_host.ordered_items()))
    button = ops.find_one(ctx.window, "crop_selection_selection_button", QAbstractButton)
    if button is None:
        step("STAGE panel 找不到框选按钮")
        return
    step(
        "STAGE panel selection button size=%dx%d accessible=%s tooltip=%s",
        button.width(),
        button.height(),
        button.accessibleName(),
        button.toolTip(),
    )
    QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
    ops.pump_events(ctx.app, 1.0)
    step("STAGE panel after click checked=%s", button.isChecked())
    _panel_facts(ctx.window, step, "panel/after-click")
    host = ops.slot_host(ctx, "canvas.selection_toolbar")
    if host is None:
        step("STAGE panel 找不到 canvas.selection_toolbar 槽位宿主")
        return
    by_name = {}
    for item_id, anchor_id, position in host.ordered_items():
        for widget in host.widgets_for_item(item_id):
            name = str(widget.accessibleName() or "")
            step(
                "STAGE panel item %s anchor=%s pos=%s name=%s visible=%s enabled=%s size=%dx%d",
                item_id,
                anchor_id,
                position,
                name,
                widget.isVisible(),
                widget.isEnabled(),
                widget.width(),
                widget.height(),
            )
            by_name[name] = widget
    add_button = by_name.get("新增框选范围")
    if add_button is not None:
        before_entries = len(ops.selection_entries(ctx))
        QTest.mouseClick(add_button, Qt.LeftButton, Qt.NoModifier, add_button.rect().center())
        ops.pump_events(ctx.app, 0.5)
        after_entries = len(ops.selection_entries(ctx))
        step("STAGE panel 新增框选范围 entries %d -> %d", before_entries, after_entries)
    edc_button = by_name.get("生成 EDC")
    if edc_button is None:
        step("STAGE panel 找不到「生成 EDC」按钮")
    else:
        before = {str(getattr(item, "page_id", "")) for item in ops.list_pages(ctx)}
        QTest.mouseClick(edc_button, Qt.LeftButton, Qt.NoModifier, edc_button.rect().center())
        new_page = ops.wait_new_page(ctx, before, timeout_ms=60000)
        if new_page is None:
            step("STAGE panel 点击 E 之后没有新页面")
        else:
            step(
                "STAGE panel E 新页面 kind=%s title=%s",
                getattr(new_page, "page_kind", ""),
                getattr(new_page, "title", ""),
            )
    ops.pump_events(ctx.app, 0.5)
    step("STAGE panel END")


def _tap_stage(ctx, ops, step: _StepLog, kind: str) -> None:
    """实窗验证 1.x 左键轻点：在抬起处呼出浮窗（2D 盒体 / 3D 中心手柄）。"""
    from PyQt5.QtCore import QPoint, Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QAbstractButton

    if kind == "2d":
        page = ops.ensure_slice_page(ctx, "XY")
    else:
        page = ops.ensure_home_page_active(ctx)
    step("STAGE tap%s setup page_id=%s", kind, getattr(page, "page_id", ""))
    ops.sync_floating_toolbar(ctx)
    ops.pump_events(ctx.app, 0.3)
    button = ops.find_one(ctx.window, "crop_selection_selection_button", QAbstractButton)
    if button is None:
        step("STAGE tap%s 找不到框选按钮", kind)
        return
    if not button.isChecked():
        QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
        ops.pump_events(ctx.app, 0.8)
    vid = ops.active_view_id(ctx)
    attached, surface = ops.attached_view(ctx, vid)
    tool = ctx.canvas.active_tool(vid)
    manager = getattr(tool, "manager", None)
    controller = getattr(manager, "selection_controller", None)
    selection = getattr(controller, "selection", None)
    popup = getattr(controller, "popup", None)
    if selection is None or popup is None:
        step("STAGE tap%s 没有活动选区或浮窗（tool=%s）", kind, tool)
        return
    popup.hide()
    original_handle = manager.handle_pointer

    def _logged_handle(tool_id, event):
        action = original_handle(tool_id, event)
        step(
            "STAGE tap%s event phase=%s button=%s viewport=%s data=%s hit_overlay=%s hit_handle=%s -> %s",
            kind,
            getattr(event, "phase", ""),
            getattr(event, "button", ""),
            getattr(event, "viewport_xy", None),
            getattr(event, "data_xy", None),
            getattr(event, "hit_overlay_id", None),
            getattr(event, "hit_handle_id", None),
            action,
        )
        return action

    manager.handle_pointer = _logged_handle
    bounds = tuple(float(value) for value in selection.bounds)
    if kind == "2d":
        widget = getattr(surface, "canvas", None)
        vp = surface.map_data_to_viewport(
            (bounds[0] + bounds[1]) / 2.0, (bounds[2] + bounds[3]) / 2.0
        )
    else:
        widget = surface.widget()
        center = (
            (bounds[0] + bounds[1]) / 2.0,
            (bounds[2] + bounds[3]) / 2.0,
            (bounds[4] + bounds[5]) / 2.0,
        )
        world = ctx.canvas.map_3d_data_to_world(vid, center)
        vp = ctx.canvas.map_3d_world_to_display(vid, world) if world is not None else None
    if widget is None or vp is None:
        step("STAGE tap%s 拿不到视口落点（widget=%s vp=%s）", kind, widget, vp)
        return
    point = QPoint(int(round(float(vp[0]))), int(round(float(vp[1]))))
    from PyQt5.QtGui import QCursor

    cursor_pos = QCursor.pos()
    step(
        "STAGE tap%s viewport=(%d, %d) cursor=(%d, %d) widget=%s",
        kind,
        point.x(),
        point.y(),
        cursor_pos.x(),
        cursor_pos.y(),
        widget.__class__.__name__,
    )
    ops.send_mouse("press", widget, point)
    ctx.app.processEvents()
    step("STAGE tap%s after press gestures=%s", kind, sorted(manager._gestures.keys()))
    ops.send_mouse("release", widget, point)
    ops.pump_events(ctx.app, 0.6)
    state = manager._views.get(vid)
    step(
        "STAGE tap%s after release views=%s state_page=%s controller_page=%s active_id=%s",
        kind,
        sorted(manager._views.keys()),
        getattr(state, "page_id", None),
        getattr(controller, "page_id", None),
        getattr(controller, "active_selection_id", None),
    )
    from PyQt5 import sip as _sip

    first_button = manager._first_button("builtin.crop_selection:selection")
    step(
        "STAGE tap%s diag first_button=%s deleted=%s",
        kind,
        None if first_button is None else first_button.__class__.__name__,
        None if first_button is None else bool(_sip.isdeleted(first_button)),
    )
    state_now = manager._views.get(vid)
    step(
        "STAGE tap%s diag state=%s context=%s tool=%s",
        kind,
        state_now is not None,
        getattr(state_now, "context", None) is not None,
        getattr(state_now, "tool_id", None),
    )
    try:
        controller._sync_popup()
        step("STAGE tap%s diag sync_popup ok", kind)
        controller.popup.show_near(None, view_key=vid)
        step(
            "STAGE tap%s diag show_near ok visible=%s pos=(%d, %d)",
            kind,
            controller.popup.isVisible(),
            controller.popup.pos().x(),
            controller.popup.pos().y(),
        )
    except Exception as exc:  # noqa: BLE001
        step("STAGE tap%s diag EXC %r\n%s", kind, exc, traceback.format_exc().rstrip())
    direct = manager.show_popup_for_view(vid)
    step(
        "STAGE tap%s direct show_popup_for_view -> %s visible=%s pos=(%d, %d)",
        kind,
        direct,
        popup.isVisible(),
        popup.pos().x(),
        popup.pos().y(),
    )
    expected = cursor_pos
    step(
        "STAGE tap%s popup visible=%s pos=(%d, %d) expected=(%d, %d) match=%s",
        kind,
        popup.isVisible(),
        popup.pos().x(),
        popup.pos().y(),
        expected.x(),
        expected.y(),
        popup.pos() == expected,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="复现框选工具卡退并固定证据")
    parser.add_argument(

        "--stage", choices=("2d", "3d", "both", "panel", "tap", "tap2d", "tap3d"), default="both"
    )
    parser.add_argument("--tree", type=Path, default=DEFAULT_TREE)
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--log", type=Path, default=None)
    parser.add_argument("--pump-seconds", type=float, default=1.5)
    parser.add_argument("--hang-dump-seconds", type=float, default=600.0)
    args = parser.parse_args(argv)

    tree = Path(args.tree).resolve()
    data_path = Path(args.data).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    log_dir = tree / ".local" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = Path(args.log).resolve() if args.log else (log_dir / ("selection_crash_%s.log" % stamp))
    log_handle = open(log_path, "a", encoding="utf-8", errors="replace", buffering=1)
    try:
        # 操作系统级 stderr 也落盘：qFatal 的 C 层输出不会经过 Python 的 sys.stderr。
        os.dup2(log_handle.fileno(), 2)
    except Exception:
        pass
    faulthandler.enable(file=log_handle, all_threads=True)
    # 卡死时自动转储全部线程栈：定位主线程卡在哪一步。
    faulthandler.dump_traceback_later(
        float(args.hang_dump_seconds), repeat=False, file=log_handle, exit=False
    )
    import logging as _logging

    for _name in ("bandscope.crop_selection", "bandscope.canvas.service"):
        _logger = _logging.getLogger(_name)
        _logger.setLevel(_logging.DEBUG)
        _logger.addHandler(_logging.StreamHandler(sys.stderr))
    step = _StepLog(log_handle)
    _install_excepthooks(step)
    step("=== repro start stage=%s pid=%s log=%s", args.stage, os.getpid(), log_path)
    if not data_path.is_file():
        step("数据文件不存在：%s", data_path)
        return 2

    os.chdir(str(tree))
    if str(tree) not in sys.path:
        sys.path.insert(0, str(tree))

    # 隔离环境把代理指向死地址：自动更新检查必然失败并弹出阻塞式提示，会让长流程
    # （2D 之后接着跑 3D）卡在 QMessageBox.exec_() 上。按冒烟启动跳过自动检查调度。
    os.environ["BANDSCOPE_SMOKE"] = "1"
    paths = common.prepare_isolation(out_dir, "windows")
    from PyQt5.QtCore import QSettings, QT_VERSION_STR
    from PyQt5.QtWidgets import QApplication

    common.setup_qt_isolation(paths, QSettings)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    step(
        "qt platform=%s version=%s dpr=%s",
        app.platformName(),
        QT_VERSION_STR,
        app.primaryScreen().devicePixelRatio() if app.primaryScreen() is not None else None,
    )

    ctx = None
    runtime = None
    window = None
    ops = None
    survived = True
    try:
        import v2_ops as ops  # type: ignore

        from bandscope.contracts.services import CORE_SHELL
        from bandscope.kernel.lifecycle import KernelRuntime

        step("STAGE boot kernel")
        runtime = KernelRuntime(data_root=paths["data_root"])
        receipt = runtime.boot()
        step(
            "STAGE boot ok=%s healthy=%s activated=%s",
            getattr(receipt, "ok", None),
            getattr(receipt, "healthy", None),
            len(list(getattr(receipt, "activated", ()) or ())),
        )
        shell = runtime.services.lookup(CORE_SHELL)
        if shell is None:
            raise RuntimeError("core.shell 服务不可用")
        window = shell._ensure_window_raw()
        if window is None:
            raise RuntimeError("shell._ensure_window_raw() 返回 None")
        window.showMaximized()
        window.raise_()
        window.activateWindow()
        ops.pump_events(app, 1.0)
        step("STAGE window visible=%s size=%dx%d", window.isVisible(), window.width(), window.height())

        ctx = ops.HarnessContext(
            app=app,
            window=window,
            runtime=runtime,
            out_dir=out_dir,
            data_path=data_path,
            tree=tree,
            report=common.report_skeleton("repro", "working-tree"),
        )

        if args.stage in ("2d", "both"):
            step("STAGE 2d setup: 加载数据并创建 XY 切片页")
            page = ops.ensure_slice_page(ctx, "XY")
            step("STAGE 2d setup done page_id=%s", getattr(page, "page_id", ""))
            _click_selection(ctx, ops, step, "2d", args.pump_seconds)
        if args.stage in ("3d", "both"):
            step("STAGE 3d setup: 激活主页（3D 视图）")
            page = ops.ensure_home_page_active(ctx)
            step("STAGE 3d setup done page_id=%s", getattr(page, "page_id", ""))
            _click_selection(ctx, ops, step, "3d", args.pump_seconds)
        if args.stage == "panel":
            _panel_stage(ctx, ops, step)
        if args.stage in ("tap", "tap2d"):
            _tap_stage(ctx, ops, step, "2d")
        if args.stage in ("tap", "tap3d"):
            _tap_stage(ctx, ops, step, "3d")
    except Exception:  # noqa: BLE001
        survived = False
        step("FATAL 脚本自身异常：\n%s", traceback.format_exc().rstrip())
        return 1
    finally:
        try:
            if ctx is not None:
                ctx.close()
        except Exception:
            pass
        try:
            if window is not None:
                window.close()
                app.processEvents()
                time.sleep(0.15)
                app.processEvents()
        except Exception:
            pass
        try:
            if runtime is not None:
                runtime.shutdown()
                app.processEvents()
        except Exception:
            pass
        step("=== repro finished stage=%s survived=%s", args.stage, survived)
        try:
            log_handle.flush()
        except Exception:
            pass
    return 0 if survived else 1


if __name__ == "__main__":
    raise SystemExit(main())
