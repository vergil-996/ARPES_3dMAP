# -*- coding: utf-8 -*-
"""裁剪工具与框选工具的真实鼠标验收（裁剪 / 框选解耦后的新契约）。

验证点：
1. 工具条只有「裁剪」「框选范围」两个开关，没有独立裁空按钮，宿主也没有 btn_tb_erase；
2. 点击「裁剪」只打开裁剪工具：无编号盒框 + 固定「裁剪范围」浮窗，底部并排「裁剪 / 置空」，
   没有「移除选区」；框选按钮主动置灰、浮窗收起、框选盒框隐藏；
3. 反向切到「框选范围」：裁剪按钮置灰、浮窗收起、裁剪盒框清除，两个工具永不同时置黑；
4. 拖动标题行整窗移动；关掉再打开仍记住该视图的位置；
5. 浮窗「裁剪」「置空」一键执行：结果页标题分别为「裁剪 - 源页」「置空 - 源页」，
   执行成功后自动退出裁剪模式（按钮置灰、浮窗与盒框收起）；
6. 框选编号池按页独立，从 Z1 起；左键轻点盒框呼出「框选范围 {标号}」，
   右键不再呼出范围浮窗；删除 Z2 后下一次新建复填 Z2；
7. 「区域名称」实时更新 3D 标号与弹窗标题（中文 / 希腊字母），清空恢复 Z{id}；
8. 另一页框选从 Z1 起编号；页面重新渲染后裁剪浮窗仍在。

用法: .venv/Scripts/python.exe scripts/validation/verify_crop_window.py <npz路径>
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QEvent, QPoint, QRect, Qt, QTimer
from PyQt5.QtGui import QColor, QKeyEvent, QMouseEvent, QPainter, QPixmap
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMenu

from bandscope.ui import theme

NPZ = None
OUT_DIR = None

failures = []
#: 拖动落点：后面几步都要用它判断“窗口记住用户位置”。
state = {}


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    suffix = "" if not detail else "  " + str(detail)
    print(f"[{status}] {label}{suffix}", flush=True)
    if not condition:
        failures.append(label)


class _NullUpdateController:
    def __init__(self, *args, **kwargs):
        pass

    def check_automatically(self):
        pass

    def shutdown(self, **kwargs):
        pass


def click(button):
    QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
    QApplication.processEvents()


def type_text(widget, text):
    """逐字符发真实按键事件：会触发 textEdited，中文 / 希腊字母都能输入。"""
    QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, widget.rect().center())
    QTest.keyClick(widget, Qt.Key_A, Qt.ControlModifier)
    for char in text:
        QApplication.sendEvent(widget, QKeyEvent(QEvent.KeyPress, 0, Qt.NoModifier, char))
    QApplication.processEvents()


def drag(popup, origin, delta):
    """按真实鼠标事件序列拖动窗口：按下 → 移动 → 松开。"""
    start = popup.mapToGlobal(origin)
    events = (
        QMouseEvent(QEvent.MouseButtonPress, origin, start, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
        QMouseEvent(QEvent.MouseMove, origin + delta, start + delta, Qt.NoButton, Qt.LeftButton, Qt.NoModifier),
        QMouseEvent(QEvent.MouseButtonRelease, origin + delta, start + delta, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
    )
    for event in events:
        QApplication.sendEvent(popup, event)


def save_shot(window, popup, name):
    """把主窗口与浮窗按真实相对位置拼成一张图：桌面抓图会被别的窗口挡住。

    浮窗是独立顶层窗口，window.grab() 抓不到它，所以要分别抓、按几何位置合成。
    """
    region = window.frameGeometry().united(popup.frameGeometry())
    ratio = window.devicePixelRatioF()
    canvas = QPixmap(int(region.width() * ratio), int(region.height() * ratio))
    canvas.setDevicePixelRatio(ratio)
    canvas.fill(QColor(theme.BG_1))
    painter = QPainter(canvas)
    for widget in (window, popup):
        origin = widget.frameGeometry().topLeft() - region.topLeft()
        painter.drawPixmap(origin, widget.grab())
    painter.end()
    path = os.path.join(OUT_DIR, name)
    canvas.save(path)
    popup.grab().save(os.path.join(OUT_DIR, name.replace(".png", "_popup.png")))
    print(f"[SHOT] {path}", flush=True)


def _visible_renderer_texts(renderer):
    if renderer is None:
        return []
    props = renderer.GetViewProps()
    props.InitTraversal()
    texts = []
    for _ in range(props.GetNumberOfItems()):
        prop = props.GetNextProp()
        if not prop.GetVisibility():
            continue
        getter = getattr(prop, "GetInput", None)
        if getter is not None:
            texts.append(str(getter()))
    return texts


def main():
    global NPZ, OUT_DIR
    from scripts.validation._common import arguments
    args = arguments("crop_window")
    NPZ, OUT_DIR = str(args.data), str(args.output_dir)
    app = QApplication(sys.argv)

    import bandscope.app.refactored_app as refactored_app
    refactored_app.UpdateController = _NullUpdateController

    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *_args: None
    window.show()

    crop_controller = window.crop_controller
    popup = crop_controller.popup
    selection_controller = window.selection_controller
    selection_popup = selection_controller.popup
    screen_area = QApplication.primaryScreen().availableGeometry()

    def crop_toggle():
        # 每个视图自建悬浮工具条：结果页会开新视图，必须在用时重新取活动视图的按钮。
        return window.btn_tb_crop

    def overlay():
        return window.canvas_tool_overlay

    def current_page_id():
        spec = window.left_workspace.current_spec()
        return None if spec is None else spec.page_id

    def close_menus():
        for widget in QApplication.topLevelWidgets():
            if isinstance(widget, QMenu) and widget.isVisible():
                widget.close()

    def set_popup_bounds(bounds):
        for edit, value in zip(popup.edits, bounds):
            edit.setText(format(float(value), ".12g"))
        ok = crop_controller.commit_edits()
        check("裁剪浮窗数值可以提交", ok, {"bounds": bounds})
        return ok

    def inner_bounds(selection, fraction=0.8):
        bounds = list(selection.bounds)
        values = []
        for low, high in zip(bounds[::2], bounds[1::2]):
            values.extend((low, low + (high - low) * fraction))
        return values

    def box_handle_position(selection_id):
        """盒框第一个手柄在交互窗口里的控件坐标（逻辑像素）。"""
        import vtk

        widget = window._crop_box_widgets[selection_id]
        poly = vtk.vtkPolyData()
        returned = widget.GetPolyData(poly)
        if hasattr(returned, "GetPoints"):
            poly = returned
        point = poly.GetPoints().GetPoint(8)
        renderer = widget.GetCurrentRenderer() or window._crop_box_renderer
        renderer.SetWorldPoint(float(point[0]), float(point[1]), float(point[2]), 1.0)
        renderer.WorldToDisplay()
        display = renderer.GetDisplayPoint()
        target = window.plotter.interactor
        # display 是物理像素，控件坐标是逻辑像素：按 devicePixelRatio 换算后再命中。
        ratio = float(target.devicePixelRatioF()) or 1.0
        return QPoint(int(round(display[0] / ratio)),
                      int(round(target.height() - display[1] / ratio)))

    def click_3d_box(selection_id):
        """真实左键轻点在 3D 盒框手柄上：呼出该盒框的交互浮窗。"""
        target = window.plotter.interactor
        position = box_handle_position(selection_id)
        QTest.mouseClick(target, Qt.LeftButton, Qt.NoModifier, position)
        QApplication.processEvents()

    def drag_3d_box(selection_id):
        """按住盒框拖过点击阈值：松手不能误呼出交互浮窗。"""
        target = window.plotter.interactor
        position = box_handle_position(selection_id)
        end = position + QPoint(48, 36)
        QTest.mousePress(target, Qt.LeftButton, Qt.NoModifier, position)
        QApplication.processEvents()
        QTest.mouseMove(target, end, 60)
        QApplication.processEvents()
        QTest.mouseRelease(target, Qt.LeftButton, Qt.NoModifier, end)
        QApplication.processEvents()

    def wait_until(predicate, next_step, description, timeout_ms=90000):
        deadline = {"left": max(1, timeout_ms // 200)}

        def poll():
            try:
                ready = bool(predicate())
            except Exception:
                ready = False
            if ready:
                guarded(next_step)()
                return
            if deadline["left"] <= 0:
                failures.append(f"等待{description}超时")
                print(f"[FAIL] 等待{description}超时", flush=True)
                finish()
                return
            deadline["left"] -= 1
            QTimer.singleShot(200, poll)

        QTimer.singleShot(200, poll)

    def wait_page_change(previous_page, next_step):
        wait_until(
            lambda: current_page_id() != previous_page
            and window.current_render_context is not None
            and window._render_exact_ready,
            next_step,
            "新结果页",
        )

    def step_loaded():
        check("数据加载后 3D 视图就绪", (window.current_render_context or {}).get("view") == "3d")
        check("加载后两个工具与范围窗口默认收起",
              not crop_toggle().isChecked() and not overlay().selection_button.isChecked()
              and not overlay().selection_panel.isVisible() and not popup.isVisible()
              and window._box_mode() == "none")
        check("工具条不再有独立裁空按钮",
              not hasattr(window, "btn_tb_erase") and not hasattr(overlay(), "erase_button"))

        click(crop_toggle())
        check("点击「裁剪」只打开裁剪工具",
              crop_toggle().isChecked() and crop_controller.enabled
              and not overlay().selection_button.isChecked() and not selection_controller.enabled)
        check("框选浮窗与盒框在裁剪模式下收起",
              not selection_popup.isVisible() and not window.axis_crop_selectors)
        check("裁剪浮窗标题固定「裁剪范围」且无 Z 标号",
              popup.title_label.text() == "裁剪范围")
        check("裁剪浮窗底部并排「裁剪 / 置空」，且没有「移除选区」",
              popup.crop_button.text() == "裁剪" and popup.erase_button.text() == "置空"
              and popup.crop_button.isVisible() and popup.erase_button.isVisible()
              and not hasattr(popup, "remove_button"))
        check("裁剪盒框无编号（活动键为 0，且不画 3D 标号）",
              window._active_box_key() == 0
              and window._visible_box_entries() == [(0, crop_controller.selection, "")]
              and 0 not in window._crop_box_label_actors)
        check("裁剪草稿存在且盒框已建立",
              crop_controller.selection is not None and bool(window._crop_box_widgets))
        check("浮窗是独立浮窗（Qt.Tool + 无边框）",
              bool(popup.isWindow() and popup.windowFlags() & Qt.Tool
                   and popup.windowFlags() & Qt.FramelessWindowHint))
        check("浮窗落在屏幕内", screen_area.contains(popup.geometry()))
        anchor = crop_toggle().mapToGlobal(QPoint(0, 0))
        check(f"浮窗落在工具条左侧（窗口 {popup.pos()} / 按钮 {anchor}）",
              popup.pos().x() + popup.width() <= anchor.x())
        save_shot(window, popup, "crop_window_opened.png")
        QTimer.singleShot(400, guarded(step_drag))

    def step_drag():
        start = popup.pos()
        drag(popup, QPoint(40, 30), QPoint(120, 90))
        state["dragged"] = popup.pos()
        check(f"拖动标题行整窗移动 {popup.pos() - start}", popup.pos() == start + QPoint(120, 90))
        check("拖动后窗口仍在屏幕内", screen_area.contains(popup.geometry()))
        save_shot(window, popup, "crop_window_dragged.png")
        QTimer.singleShot(300, guarded(step_toggle))

    def step_toggle():
        click(crop_toggle())
        check("重复点击「裁剪」关闭工具并收起浮窗",
              not crop_toggle().isChecked() and not popup.isVisible()
              and window._box_mode() == "none")
        check("关闭工具只收起界面，裁剪草稿按页保留",
              crop_controller.selection is not None
              and crop_controller.selection_for_page(current_page_id()) is not None)
        click(crop_toggle())
        check(f"再次打开裁剪回到用户拖到的位置 {state['dragged']}",
              crop_toggle().isChecked() and popup.isVisible() and popup.pos() == state["dragged"])
        QTimer.singleShot(300, guarded(step_crop_execute))

    def step_crop_execute():
        selection = crop_controller.selection
        page = current_page_id()
        state["crop_source"] = page
        set_popup_bounds(inner_bounds(selection, 0.75))
        save_shot(window, popup, "crop_window_erase_mode.png")
        click(popup.crop_button)
        wait_page_change(page, step_crop_done)

    def step_crop_done():
        spec = window.left_workspace.current_spec()
        check("浮窗「裁剪」创建裁剪结果页", spec is not None and spec.page_id != state["crop_source"])
        check("裁剪结果标题以「裁剪 - 」开头", spec.title.startswith("裁剪 - "))
        check("裁剪成功后自动退出裁剪模式",
              not crop_toggle().isChecked() and window._box_mode() == "none"
              and not popup.isVisible() and crop_controller.selection is None
              and not window._crop_box_widgets)
        click(crop_toggle())
        check("结果页重新打开裁剪工具得到新的无编号草稿",
              crop_toggle().isChecked() and popup.isVisible()
              and crop_controller.selection is not None and window._active_box_key() == 0)
        selection = crop_controller.selection
        state["erase_source"] = current_page_id()
        set_popup_bounds(inner_bounds(selection, 0.6))
        click(popup.erase_button)
        wait_page_change(state["erase_source"], step_erase_done)

    def step_erase_done():
        spec = window.left_workspace.current_spec()
        check("浮窗「置空」创建置空结果页", spec is not None and spec.page_id != state["erase_source"])
        check("置空结果标题以「置空 - 」开头", spec.title.startswith("置空 - "))
        check("置空成功后同样自动退出裁剪模式",
              not crop_toggle().isChecked() and window._box_mode() == "none"
              and not popup.isVisible() and not window._crop_box_widgets)
        state["erase_page"] = spec.page_id

        for tool, name in ((crop_toggle(), "裁剪"), (overlay().selection_button, "框选范围")):
            check(f"「{name}」开关在工具条初级布局",
                  tool.parentWidget() is overlay()
                  and overlay().selection_panel.layout().indexOf(tool) < 0)
        for button in (overlay().new_region_button, overlay().edc_button,
                       overlay().slice_dos_button):
            check(f"「{button.toolTip()}」位于框选次级栏",
                  button.parentWidget() is overlay().selection_panel)

        click(overlay().selection_button)
        QTest.qWait(100)  # 次级工具条可能延迟一拍显示
        parent = overlay().parentWidget()
        anchor = overlay().selection_button.mapToGlobal(QPoint(0, 0))
        panel_rect = QRect(overlay().selection_panel.mapToGlobal(QPoint(0, 0)),
                           overlay().selection_panel.size())
        parent_rect = QRect(parent.mapToGlobal(QPoint(0, 0)), parent.size())
        check(f"次级工具条落在主按钮左侧并留在所属视图内（{panel_rect} / 按钮 {anchor}）",
              panel_rect.x() + panel_rect.width() + 8 <= anchor.x()
              and parent_rect.contains(panel_rect))
        check("切到「框选范围」时裁剪按钮置灰、浮窗收起",
              overlay().selection_button.isChecked() and selection_controller.enabled
              and not crop_toggle().isChecked() and not popup.isVisible()
              and not crop_controller.enabled)
        check("框选首个盒框从 Z1 起且浮窗默认收起",
              [entry.selection_id for entry in selection_controller.entries_for_page()] == [1]
              and selection_controller.selection_label(1) == "Z1"
              and not selection_popup.isVisible())
        click(overlay().new_region_button)
        check("新增第二个框选盒框得到 Z2",
              [entry.selection_id for entry in selection_controller.entries_for_page()] == [1, 2]
              and selection_controller.active_selection_id == 2)

        # 左键轻点 3D 盒框呼出交互框；浮窗只有名称、坐标与移除选区。
        click_3d_box(2)
        check("左键轻点盒框呼出「框选范围 {标号}」",
              selection_popup.isVisible()
              and selection_popup.title_label.text() == "框选范围 Z2"
              and selection_controller.active_selection_id == 2)
        check("框选浮窗含区域名称与移除选区，且没有裁剪/置空",
              selection_popup.name_edit.isVisible()
              and selection_popup.remove_button.text() == "移除选区"
              and not hasattr(selection_popup, "crop_button")
              and not hasattr(selection_popup, "erase_button"))
        selection_popup.grab().save(os.path.join(OUT_DIR, "crop_window_selection_box.png"))

        # 改名实时刷新 3D 标号与标题（中文 / 希腊字母）。
        type_text(selection_popup.name_edit, "区域A")
        texts = _visible_renderer_texts(getattr(window, "_crop_box_renderer", None))
        check("改名「区域A」实时更新 3D 标号与弹窗标题",
              selection_popup.title_label.text() == "框选范围 区域A"
              and "区域A" in texts, {"texts": texts})
        type_text(selection_popup.name_edit, "Γ点")
        texts = _visible_renderer_texts(getattr(window, "_crop_box_renderer", None))
        check("希腊字母「Γ点」实时更新 3D 标号与弹窗标题",
              selection_popup.title_label.text() == "框选范围 Γ点"
              and "Γ点" in texts, {"texts": texts})
        QTest.keyClick(selection_popup.name_edit, Qt.Key_A, Qt.ControlModifier)
        QTest.keyClick(selection_popup.name_edit, Qt.Key_Backspace)
        QApplication.processEvents()
        check("清空名称恢复 Z{编号}",
              selection_popup.title_label.text() == "框选范围 Z2"
              and selection_controller.selection_label(2) == "Z2")

        # 右键不再呼出范围浮窗（工具模式下只弹轴标题菜单）。
        selection_popup.hide()
        QApplication.processEvents()
        QTimer.singleShot(150, close_menus)
        QTimer.singleShot(500, close_menus)
        QTest.mouseClick(window.plotter.interactor, Qt.RightButton, Qt.NoModifier,
                         window.plotter.interactor.rect().center())
        QApplication.processEvents()
        QTest.qWait(700)
        close_menus()
        check("右键画布不再呼出框选交互框",
              not selection_popup.isVisible() and overlay().selection_button.isChecked())

        # 拖动盒框（位移超过 4px 阈值）不能误弹交互框。
        drag_3d_box(2)
        check("拖动盒框不误呼出框选交互框",
              not selection_popup.isVisible() and overlay().selection_button.isChecked())

        # 移除 Z2，再由下一次新建复填最小空闲编号。
        click_3d_box(2)
        click(selection_popup.remove_button)
        check("「移除选区」只删除该盒框",
              [entry.selection_id for entry in selection_controller.entries_for_page()] == [1]
              and not selection_popup.isVisible())
        click(overlay().new_region_button)
        check("删除后下一次新建复填最小空闲编号",
              [entry.selection_id for entry in selection_controller.entries_for_page()] == [1, 2]
              and selection_controller.selection_label(2) == "Z2")

        # 两个工具互斥：从框选切到裁剪，框选浮窗与盒框全部收起。
        click(crop_toggle())
        check("从框选切到裁剪时框选主动置灰并收起盒框",
              crop_toggle().isChecked() and not overlay().selection_button.isChecked()
              and crop_controller.enabled and not selection_controller.enabled
              and not selection_popup.isVisible()
              and set(window._crop_box_widgets) == {0}
              and crop_controller.selection is not None)
        check("切到裁剪后浮窗仍是「裁剪范围」且只有裁剪/置空",
              popup.isVisible() and popup.title_label.text() == "裁剪范围"
              and not hasattr(popup, "remove_button"))
        click(crop_toggle())
        QTimer.singleShot(300, guarded(step_other_page))

    def step_other_page():
        state["previous_page"] = current_page_id()
        overlay().preset_buttons["xy"].click()
        wait_page_change(state["previous_page"], step_other_page_ready)

    def step_other_page_ready():
        wait_until(
            lambda: (window.current_render_context or {}).get("view") == "2d",
            lambda: step_other_page_check(),
            "2D 积分页",
        )

    def step_other_page_check():
        if not overlay().selection_button.isChecked():
            click(overlay().selection_button)
        ids = [entry.selection_id for entry in selection_controller.entries_for_page()]
        check("另一页框选编号独立从 Z1 起", ids == [1], {"ids": ids})
        window.left_workspace.activate_page(state["erase_page"])
        wait_until(
            lambda: current_page_id() == state["erase_page"]
            and window._render_exact_ready,
            step_back_page,
            "返回置空结果页",
        )

    def step_back_page():
        if window._box_mode() != "box_select":
            click(overlay().selection_button)
        ids = [entry.selection_id for entry in selection_controller.entries_for_page()]
        check("返回原页仍保留自己的 Z1/Z2 编号", ids == [1, 2], {"ids": ids})
        click(overlay().selection_button)
        click(crop_toggle())
        check("重新打开裁剪用于重新渲染检查", popup.isVisible())
        window.global_refresh()
        QTimer.singleShot(2500, guarded(step_after_refresh))

    def step_after_refresh():
        check("裁剪工具打开期间重新渲染后浮窗仍然回来", popup.isVisible())
        check("重新渲染后裁剪草稿仍然有效", crop_controller.selection is not None)
        save_shot(window, popup, "crop_window_after_refresh.png")
        click(crop_toggle())
        check("最终点击「裁剪」关闭工具且不残留浮窗",
              not popup.isVisible() and window._box_mode() == "none")
        finish()

    def finish():
        if failures:
            print(f"[RESULT] {len(failures)} 项失败", flush=True)
            app.exit(1)
        else:
            print("[RESULT] 全部通过", flush=True)
            app.exit(0)

    def guarded(step):
        def run():
            try:
                step()
            except Exception as exc:  # 验收脚本把异常算作失败，不挂死
                failures.append(f"{step.__name__}: {exc!r}")
                print(f"[FAIL] {step.__name__} 抛出异常 {exc!r}", flush=True)
                finish()
        return run

    window.load_data(NPZ)
    QTimer.singleShot(6000, guarded(step_loaded))
    QTimer.singleShot(180000, lambda: app.exit(2))  # 兜底防挂死

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
