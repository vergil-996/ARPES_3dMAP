"""外部定标求解器的参数输入和宿主确认界面。"""
from __future__ import annotations

import json
from functools import partial

from PyQt5.QtCore import QThread, Qt
from PyQt5.QtWidgets import QAction, QApplication, QMenu, QMessageBox

from bandscope.contracts.services import EXT_CALIBRATION_SOLVERS
from bandscope.ui.parameter_dialog import edit_parameters
from .delegation import PREVIEW, REQUEST


def confirm_preview(runtime, preview):
    app = QApplication.instance()
    if (not isinstance(app, QApplication) or QThread.currentThread() != app.thread()
            or app.platformName() in ("offscreen", "minimal")):
        return None
    prompt, apply_button = _confirmation_dialog(runtime._main_window_parent(), preview)
    try:
        prompt.exec_()
        return prompt.clickedButton() is apply_button
    finally:
        prompt.deleteLater()


def _confirmation_dialog(parent, preview):
    prompt = QMessageBox(parent)
    prompt.setWindowTitle("确认应用定标")
    prompt.setTextFormat(Qt.PlainText)
    prompt.setText(f"将定标应用于「{preview['source_name']}」？")
    rows = []
    for role, change in preview["changes"].items():
        old, new = change["old"], change["new"]
        maximum = change["max_abs_change"]
        summary = f"（最大变化 {maximum:.7g}）" if maximum is not None else ""
        rows.append(
            f"{role} 轴（{change['length']} 点）  "
            f"{old[0]:.7g} 至 {old[1]:.7g} {change['old_unit']} → "
            f"{new[0]:.7g} 至 {new[1]:.7g} {change['new_unit']}{summary}"
        )
    rows.append(f"将更新原数据源坐标，并换算关联的 {len(preview['affected_pages'])} 个页面及其选区。")
    rows.append(f"求解器  {preview['solver_id']}  v{preview['version']}")
    if preview.get("evidence"):
        rows.append("依据  " + json.dumps(preview["evidence"], ensure_ascii=False, default=str)[:300])
    prompt.setInformativeText("\n".join(rows))
    prompt.setDetailedText(json.dumps(preview, ensure_ascii=False, indent=2, default=str))
    apply_button = prompt.addButton("应用定标", QMessageBox.AcceptRole)
    cancel = prompt.addButton("放弃", QMessageBox.RejectRole)
    prompt.setDefaultButton(cancel)
    prompt.setEscapeButton(cancel)
    return prompt, apply_button


def solver_menu(runtime):
    if runtime is None or runtime._closed:
        return None
    pid = runtime.solver_menu_page
    page = runtime._workspace.get_page(pid) if pid is not None else runtime._workspace.active_page()
    if page is None or not page.source_id:
        return None
    items = runtime.list_calibration_solvers()
    if not items:
        return None
    action = QAction("外部定标求解器")
    menu = QMenu()
    action.setMenu(menu)
    action.solver_menu = menu  # QAction.setMenu 不持有菜单对象。
    for item in items:
        option = menu.addAction(item["display_name"] + "…")
        option.setProperty("solver_id", item["solver_id"])
        option.setToolTip(item["unavailable_reason"] or item["description"])
        option.setEnabled(item["available"])
        option.triggered.connect(partial(_run_solver, runtime, page, item["solver_id"]))
    return action


def _run_solver(runtime, page, sid, checked=False):
    if runtime._closed:
        return
    try:
        handle = runtime._ctx.extensions.resolve(EXT_CALIBRATION_SOLVERS, sid)
        params = edit_parameters(handle.descriptor.display_name, handle.descriptor.metadata.get("schema"), {})
        if params is None:
            return
        if not handle.is_valid():
            runtime._notify("warning", "求解器已变化，请重新选择。")
            return
        receipt = runtime._shell.execute_command(
            PREVIEW, solver_id=sid, params=params, source_id=page.source_id, page_id=page.page_id,
        )
        if receipt.ok and receipt.result.get("ok"):
            receipt = runtime._shell.execute_command(REQUEST, candidate_id=receipt.result["candidate_id"])
        if not receipt.ok:
            runtime._notify("warning", receipt.message)
        else:
            result = receipt.result
            runtime._notify("info" if result["ok"] or result.get("status") == "cancelled" else "warning",
                            result["message"])
    except Exception as exc:
        runtime._notify("warning", f"无法完成定标。{exc}")
