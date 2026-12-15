"""Window-local Qt input. Never drive the system cursor or synthesize global shortcuts."""
import re
import uuid

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PyQt5.QtGui import QMouseEvent, QWheelEvent
from PyQt5.QtWidgets import (
    QAbstractButton, QAbstractSlider, QApplication, QComboBox, QDialog, QDoubleSpinBox,
    QLineEdit, QMenu, QScrollBar, QSpinBox, QTabBar, QWidget,
)

from bandscope.agent.tools import Rejected
from bandscope.app.agent_controls import number, parse, require

# Dialogs that edit analysis parameters. Credentials, file pickers, permission
# prompts, installation and global settings are never delegated.
_DIALOGS = {"AxisAssignmentDialog", "AxisTitleDialog", "ThreeAxisTitlesDialog", "DrawingRatioDialog",
            "EnergyCalibrationDialog", "MomentumCalibrationDialog", "_ParameterDialog",
            "PathNodeRenameDialog"}


def _token(obj):
    token = obj.property("_bandscopeAgentId")
    if not token:
        token = uuid.uuid4().hex
        obj.setProperty("_bandscopeAgentId", token)
    return "widget." + token


def _label(text):
    text = text.strip().split("\n")[0]
    if re.search(r"[\\/]|://|sk-|@|[.](?:npz|npy|h5|csv|zip)\b", text, re.I):
        return ""
    return text[:60]


def _describe(c):
    if isinstance(c, QAbstractButton):
        result = dict(input="click", label=_label(c.text() or c.toolTip()))
        if c.isCheckable():
            result.update(value=c.isChecked(), input="true/false or click")
        return result
    if isinstance(c, (QDoubleSpinBox, QSpinBox, QAbstractSlider)):
        if isinstance(c, QScrollBar) or (hasattr(c, "isReadOnly") and c.isReadOnly()):
            return
        return dict(input="number", value=c.value(), min=c.minimum(), max=c.maximum())
    if isinstance(c, (QComboBox, QTabBar)):
        if not c.count():
            return
        result = dict(input="zero-based index", value=c.currentIndex(), count=c.count())
        if isinstance(c, QTabBar):
            result["tabs"] = [_label(c.tabText(i)) for i in range(c.count())]
        return result
    if (isinstance(c, QLineEdit) and c.echoMode() == QLineEdit.Normal and not c.isReadOnly()
            and not isinstance(c.parentWidget(), (QDoubleSpinBox, QSpinBox, QComboBox))):
        return dict(input="text", limit=min(256, c.maxLength()))


def _roots(w):
    modal = QApplication.activeModalWidget()
    if modal and modal.window() != w:
        if modal not in w.findChildren(QDialog) or type(modal).__name__ not in _DIALOGS:
            return
        yield "dialog", modal
        return
    for name, root in (("display", w.page_render), ("analysis", w.page_control_blank),
                       ("overlay", w.canvas_tool_overlay),
                       ("timeline", w.timeline_bar), ("toolbar", w.toolbar),
                       ("selection", w.selection_controller.popup), ("crop", w.crop_controller.popup)):
        # The active overlay fades when the modeless assistant receives focus.
        if name == "overlay" or root.isVisibleTo(w):
            yield name, root
    for dialog in w.findChildren(QDialog):
        if dialog.isVisible() and type(dialog).__name__ in _DIALOGS:
            yield "dialog", dialog


def _inventory(w):
    if QApplication.activeModalWidget() is None:
        yield "widget.axis_assignment", w, dict(area="command", kind="action", input="click",
                                               label="轴分配、标定与绘制比例")
        if w._camera_view_active():
            yield "widget.axis_titles", w, dict(area="command", kind="action",
                                                input="click", label="三维轴标题")
        for key, label, _ in w._integration_actions_for_parent(w.left_workspace.current_page_id):
            if not key.startswith("builtin:") and len(key) <= 114:
                yield "widget.plugin." + key, w, dict(area="command", kind="plugin",
                                                     input="click", label=_label(label))
    for area, root in _roots(w):
        for c in root.findChildren(QWidget):
            if (not c.isEnabled() or not c.isVisibleTo(root) or c.window() != root.window()
                    or c is w.btn_agent or w.source_switcher_bar.isAncestorOf(c)):
                continue
            info = _describe(c)
            if info is None:
                continue
            field = next((k for parent in (root, c.parentWidget())
                          for k, v in vars(parent).items() if v is c), "")
            info.update(area=area, kind=type(c).__name__, field=field or c.objectName()[:48])
            yield _token(c), c, info
        for menu in root.findChildren(QMenu):
            if not menu.isVisible():
                continue
            for action in menu.actions():
                if action.isVisible() and action.isEnabled() and not action.isSeparator():
                    yield _token(action), action, dict(area="menu", kind="action",
                                                     input="click", label=_label(action.text()))


def _apply(c, info, value):
    if isinstance(c, QLineEdit):
        require(len(value) <= info["limit"] and value.isprintable())
        old = c.text()
        c.setText(value)
        if not c.hasAcceptableInput():
            c.setText(old)
            raise Rejected("invalid_value")
        c.textEdited.emit(value)
        c.editingFinished.emit()
        return
    v = parse(value)
    if isinstance(c, (QComboBox, QTabBar)):
        require(type(v) is int and 0 <= v < c.count())
        if isinstance(c, QTabBar):
            require(c.isTabEnabled(v))
        else:
            require(bool(c.model().flags(c.model().index(v, c.modelColumn())) & Qt.ItemIsEnabled))
        c.setCurrentIndex(v)
        if isinstance(c, QComboBox):
            c.activated[int].emit(v)
    else:
        require(type(v) is int or isinstance(c, QDoubleSpinBox))
        c.setValue(number(v, c.minimum(), c.maximum()))
        if isinstance(c, QAbstractSlider):
            c.sliderReleased.emit()
        else:
            c.editingFinished.emit()


def _defer_click(session, args, c, info):
    v = parse(args["value"])
    if v != "click":
        require(type(v) is bool and isinstance(c, QAbstractButton) and c.isCheckable())
        if c.isChecked() == v:
            return "控件已处于目标状态"
    w = session.window

    def dispatch():
        # A click can enter a nested Qt event loop. Return to the caller first
        # so a follow-up tool can inspect and interact with the opened dialog.
        try:
            session._check()
            if (w.source_manager.active_id != args["source_id"]
                    or w.left_workspace.current_page_id != args["page_id"]
                    or not w.left_workspace.view_for_page(args["page_id"])):
                return
            key = args["control_id"]
            if not any(t == key and item is c and current == info for t, item, current in _inventory(w)):
                return
            if key == "widget.axis_assignment":
                w.on_source_assignment_requested()
            elif key == "widget.axis_titles":
                w._edit_three_d_axis_titles()
            elif key.startswith("widget.plugin."):
                w._on_page_create_requested(args["page_id"], key.removeprefix("widget.plugin."))
            elif isinstance(c, QAbstractButton):
                c.click()
            else:
                c.trigger()
        except (Rejected, RuntimeError):
            return
    QTimer.singleShot(0, dispatch)
    return "已排队点击，请再次检查控件或弹窗"


def _surfaces(w):
    if QApplication.activeModalWidget() is not None:
        return {}
    targets = {"plot": w.left_display_stack.currentWidget(),
               "opacity": w.page_render.opacity_editor.curve,
               "levels": w.page_render.levels_editor,
               "colormap": w.page_render.colormap_range_editor,
               "timeline": w.timeline_bar.slider_time}
    return {"canvas." + key: c for key, c in targets.items()
            if isinstance(c, QWidget) and c.isVisibleTo(w) and c.isEnabled()}


def _pointer(c, value):
    require(isinstance(value, dict) and not value.keys() - {"points", "wheel", "button"})
    points = value.get("points")
    require(isinstance(points, list) and 1 <= len(points) <= 80)
    path = []
    for pair in points:
        require(isinstance(pair, list) and len(pair) == 2)
        path.append(QPointF(number(pair[0], 0, 1) * (c.width() - 1),
                            number(pair[1], 0, 1) * (c.height() - 1)))
    if "wheel" in value:
        ticks = value["wheel"]
        require(len(path) == 1 and type(ticks) is int and 1 <= abs(ticks) <= 20)
        QApplication.sendEvent(c, QWheelEvent(path[0], QPointF(c.mapToGlobal(path[0].toPoint())),
                              QPoint(), QPoint(0, 120 * ticks), Qt.NoButton, Qt.NoModifier,
                              Qt.NoScrollPhase, False))
        return
    button = value.get("button", "left")
    require(button in ("left", "middle"))
    btn = Qt.LeftButton if button == "left" else Qt.MiddleButton

    def send(kind, pos, button, buttons):
        event = QMouseEvent(kind, pos, QPointF(c.mapToGlobal(pos.toPoint())),
                            button, buttons, Qt.NoModifier)
        QApplication.sendEvent(c, event)

    send(QEvent.MouseButtonPress, path[0], btn, btn)
    for pos in path[1:]:
        send(QEvent.MouseMove, pos, Qt.NoButton, btn)
    send(QEvent.MouseButtonRelease, path[-1], btn, Qt.NoButton)


def widgets(session, args):
    w = session.window
    key = args.get("control_id")
    if key is None:
        search = args.get("search", "").casefold()
        if args["section"] == "canvas":
            items = {k: dict(size=[c.width(), c.height()],
                            input='{"points":[[x,y],...]} 0..1 from top left, click or drag; optional wheel integer or button middle')
                     for k, c in _surfaces(w).items()}
        else:
            items = {k: info for k, _, info in _inventory(w)}
        entries = {k: v for k, v in items.items() if search in (k + str(v)).casefold()}
        return dict(ok=True, controls=entries, summary=f"已读取 {len(entries)} 个界面控件")
    if key.startswith("canvas."):
        c = _surfaces(w).get(key)
        if c is None:
            raise Rejected("stale_target", reason="control_missing", field="control_id",
                           executed=False, requires_user=False,
                           next_action="画布目标已变化：请重新调用 inspect_controls(section='canvas') "
                                       "获取最新控件后再只重试该步骤。")
        _pointer(c, parse(args["value"]))
        return dict(ok=True, summary="已向画布发送手势", page_id=w.left_workspace.current_page_id)
    for token, c, info in _inventory(w):
        if key != token:
            continue
        if session.mode == "auto" and (info["area"] in ("toolbar", "menu", "dialog", "command")
                                       or c is w.canvas_tool_overlay.export_button):
            if not session.confirm or not session.confirm("operate_control", dict(args, widget=info)):
                raise Rejected("declined")
            session._check()
            if (w.source_manager.active_id != args["source_id"]
                    or w.left_workspace.current_page_id != args["page_id"]
                    or not any(t == key and item is c and current == info for t, item, current in _inventory(w))):
                raise Rejected("stale_target", reason="control_changed", field="control_id",
                               executed=False, requires_user=True,
                               next_action="确认期间页面或控件已变化，已拒绝本次操作；"
                                           "请重新核对当前页面与控件后再决定是否执行。")
        if isinstance(c, QAbstractButton) or info["area"] in ("menu", "command"):
            return dict(ok=True, summary=_defer_click(session, args, c, info), dispatched=True)
        _apply(c, info, args["value"])
        return dict(ok=True, summary="已操作界面控件", control=_describe(c))
    raise Rejected("unknown_control")
