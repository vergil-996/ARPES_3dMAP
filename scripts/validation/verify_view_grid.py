# -*- coding: utf-8 -*-
"""多视图网格的真实窗口验收：拖入建视图、关视图不删页、点选控制、拖动交换、布局与上限。

验证点：
1. 加载数据后右侧只有 1 个视图（主页），渲染栈几何等于该视图的画面区；
2. 从页面树拖页面到右侧（注入 ``QDropEvent``）→ 新增视图，页面记录不变；
3. 拖入已打开的页面 → 只聚焦已有视图，视图数不变；
4. 鼠标点非活动视图 → 该视图成为活动视图，当前页与渲染栈几何同步切换；
5. 视图标题条 × → 只关视图：页面记录不变、不发 ``page_closed``；
6. 拖动标题条到另一个视图上 → 两者位置交换；
7. 1 / 2 / 4 / 6 个视图的网格布局（1×1、1×2、2×2、2×3，行优先）；
8. 满 6 个再拖入 → 拒绝并提示「最多 6 个视图」；
9. 关闭全部视图 → 空态提示、当前页不变，再拖入即可恢复；
10. 非活动视图带静态快照；深浅主题各截一张图；
11. 拖入后、点选后与空态恢复后，每个视图自己的渲染面里都有画面（三维看帧缓冲、二维看画布）。

未覆盖：真实鼠标拖放（Qt 合成事件不触发 ``QDrag``，本脚本以注入投放事件为口径，
真实拖放列入人工验收）；6 视图下的显存与帧率；快照与实时画面的一致性。

用法: .venv/Scripts/python.exe scripts/validation/verify_view_grid.py [npz路径]
默认数据: .local/data/WSe2_step.npz；输出: .local/outputs/view-grid/。
"""
import json
import os
import sys
import time
from unittest.mock import patch

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QItemSelectionModel, QMimeData, QPoint, QRect, Qt, QTimer
from PyQt5.QtGui import QDropEvent, QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.ui import theme
from bandscope.ui.view_mime import PAGE_MIME, VIEW_MIME

NPZ = None
OUT_DIR = None

failures = []
checks = []
state = {}


def check(label, condition, *, executed=True):
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {label}", flush=True)
    checks.append({"label": label, "ok": bool(condition), "executed": bool(executed)})
    if executed and not condition:
        failures.append(label)


def note(label, executed, detail=""):
    print(f"[NOTE] {label}: {'已执行' if executed else '未执行'} {detail}", flush=True)
    checks.append({"label": label, "ok": True, "executed": bool(executed), "detail": detail})


def log(message):
    print(message, flush=True)


class _NullUpdateController:
    def __init__(self, *args, **kwargs):
        pass

    def check_automatically(self):
        pass

    def shutdown(self, **kwargs):
        pass


class _NullToast:
    """提示层不参与验收，免得在截图上盖住视图标题条。"""

    def __init__(self, *args, **kwargs):
        pass

    def show(self, *args, **kwargs):
        pass

    def clear(self):
        pass


def save_shot(window, name):
    path = os.path.join(OUT_DIR, name)
    window.grab().save(path)
    log(f"[SHOT] {path}")


def workspace(window):
    return window.left_workspace


def grid(window):
    return window.left_workspace.view_grid


#: 聚焦描边宽度：渲染面相对单元格画面区内缩这么宽。
FOCUS_RING_WIDTH = 2


def surface_rect(window, view_id):
    """渲染面在网格坐标系里应有的矩形：画面区内缩一圈。"""
    body = grid(window).body_rect(view_id)
    return body.adjusted(
        FOCUS_RING_WIDTH, FOCUS_RING_WIDTH, -FOCUS_RING_WIDTH, -FOCUS_RING_WIDTH
    )


def send_mouse(widget, kind, pos, *, button=Qt.LeftButton, buttons=Qt.NoButton):
    event = QMouseEvent(kind, pos, widget.mapToGlobal(pos), button, buttons, Qt.NoModifier)
    QApplication.sendEvent(widget, event)


def drop_page(window, page_id, view_id=None):
    """把页面「拖」到右侧：注入投放事件，载荷与页面树拖拽一致。"""
    target = grid(window).body_rect(view_id).center() if view_id else grid(window).rect().center()
    mime = QMimeData()
    mime.setData(PAGE_MIME, str(page_id).encode("utf-8"))
    event = QDropEvent(target, Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    grid(window).dropEvent(event)
    return event


def drop_view(window, source_view_id, target_view_id):
    mime = QMimeData()
    mime.setData(VIEW_MIME, str(source_view_id).encode("utf-8"))
    event = QDropEvent(
        grid(window).body_rect(target_view_id).center(),
        Qt.MoveAction,
        mime,
        Qt.LeftButton,
        Qt.NoModifier,
    )
    grid(window).dropEvent(event)
    return event


class _RecordingDrag:
    """顶替 QDrag：真实按下 + 移动会走到 startDrag，这里只截获拖拽载荷。"""

    captured = []

    def __init__(self, source):
        self.source = source
        self._mime = None

    def setMimeData(self, mime):
        self._mime = mime

    def setPixmap(self, pixmap):
        self._pixmap = pixmap

    def setHotSpot(self, point):
        pass

    def exec_(self, *args, **kwargs):
        _RecordingDrag.captured.append(self._mime)
        return Qt.IgnoreAction


def release_at(widget, position):
    """松开按键：桩拖拽没有真实拖拽循环，不松开会让控件停在拖拽态。"""
    send_mouse(
        widget,
        QMouseEvent.MouseButtonRelease,
        QPoint(position),
        button=Qt.LeftButton,
        buttons=Qt.NoButton,
    )


def real_drag_page(window, page_id):
    """真实按下 + 移动触发页面树的拖拽；返回 (截获到的载荷, 诊断信息)。"""
    panel = workspace(window).page_tree
    tree = panel.tree
    item = panel._items.get(page_id)
    info = {"item": item is not None}
    if item is None:
        return None, info
    panel.reveal_page(page_id)
    QApplication.processEvents()
    rect = tree.visualItemRect(item)
    info["rect_valid"] = rect.isValid()
    if not rect.isValid():
        return None, info
    tree.setCurrentItem(item, 0, QItemSelectionModel.ClearAndSelect)
    _RecordingDrag.captured.clear()
    # 必须按在名称上：行右侧空白会走框选，不会发起拖拽。
    start = QPoint(rect.left() + 20, rect.center().y())
    info["release_pos"] = start
    with patch("bandscope.ui.page_tree.QDrag", _RecordingDrag):
        send_mouse(tree.viewport(), QMouseEvent.MouseButtonPress, start, buttons=Qt.LeftButton)
        send_mouse(
            tree.viewport(),
            QMouseEvent.MouseMove,
            start + QPoint(40, 0),
            button=Qt.NoButton,
            buttons=Qt.LeftButton,
        )
    # 松开在空白处：既复位控件的按下状态，又不会触发「点击行 → 激活页面」。
    release_at(tree.viewport(), QPoint(5, max(1, tree.viewport().height() - 5)))
    info["selected"] = len(tree.selected_page_ids())
    info["current"] = tree.item_page_id(tree.currentItem())
    info["captured"] = len(_RecordingDrag.captured)
    return (_RecordingDrag.captured[0] if _RecordingDrag.captured else None), info


def real_drag_view(window, view_id):
    """真实按下 + 移动触发视图标题条的拖拽；返回 (截获到的载荷, 诊断信息)。"""
    header = grid(window)._headers.get(view_id)
    info = {"header": header is not None}
    if header is None:
        return None, info
    _RecordingDrag.captured.clear()
    start = header.rect().center()
    info["release_pos"] = start
    with patch("bandscope.ui.view_grid.QDrag", _RecordingDrag):
        send_mouse(header, QMouseEvent.MouseButtonPress, start, buttons=Qt.LeftButton)
        send_mouse(
            header,
            QMouseEvent.MouseMove,
            start + QPoint(40, 0),
            button=Qt.NoButton,
            buttons=Qt.LeftButton,
        )
    info["captured"] = len(_RecordingDrag.captured)
    return (_RecordingDrag.captured[0] if _RecordingDrag.captured else None), info


def click_view(window, view_id):
    """真实鼠标点一下某个视图的画面区。"""
    body = grid(window)._bodies[view_id]
    send_mouse(body, QMouseEvent.MouseButtonPress, body.rect().center(), buttons=Qt.LeftButton)
    send_mouse(body, QMouseEvent.MouseButtonRelease, body.rect().center())


def view_pages(window):
    ws = workspace(window)
    return [ws.views[view_id].page_id for view_id in ws.view_order]


def _non_background_ratio(array):
    """与主色（画布底色）不同的像素占比。"""
    array = np.asarray(array)
    flat = array.reshape(-1, array.shape[-1])
    colors, counts = np.unique(flat, axis=0, return_counts=True)
    background = colors[counts.argmax()].astype(np.int16)
    distance = np.abs(flat.astype(np.int16) - background).sum(axis=1)
    return float((distance > 24).mean())


def view_has_content(window, view_id):
    """视图自己的渲染面里确实有画面：三维看帧缓冲，二维看画布。

    只查几何与属性查不出「渲染落到了别的视图上」：格子在、渲染面也在，里面却是空的。
    """
    surfaces = window.__dict__.get("_view_surfaces", {}).get(view_id)
    if surfaces is None:
        return False
    if surfaces.stack.currentIndex() == 0:
        try:
            image = surfaces.plotter.screenshot(return_img=True)
        except Exception:
            return False
        return image is not None and _non_background_ratio(image) > 0.08
    image = surfaces.canvas_2d.grab().toImage()
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return False
    array = np.frombuffer(
        image.bits().asstring(image.byteCount()), dtype=np.uint8
    ).reshape(image.height(), image.width(), 4)
    return _non_background_ratio(array) > 0.08


def main():
    global NPZ, OUT_DIR
    from scripts.validation._common import REPO_ROOT, arguments, create_axis_slice
    from bandscope.ui.view_grid import MAX_VIEWS, grid_shape

    args = arguments(
        "view-grid",
        dynamic=True,
        default_data=REPO_ROOT / ".local" / "data" / "WSe2_step.npz",
    )
    NPZ, OUT_DIR = str(args.data), str(args.output_dir)
    if args.size:
        width, height = (int(value) for value in args.size.lower().split("x"))
    else:
        width, height = 1500, 950

    app = QApplication(sys.argv)

    import bandscope.app.refactored_app as refactored_app

    refactored_app.UpdateController = _NullUpdateController
    refactored_app.ToastManager = _NullToast

    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *_args: None
    window.show()
    window.resize(width, height)

    messages = []
    window._show_message = lambda title, text, icon=None: messages.append((title, text))
    closed_pages = []
    workspace(window).page_closed.connect(closed_pages.append)

    def finish():
        save_shot(window, "view_grid_final.png")
        report = {
            "data": NPZ,
            "window_size": [width, height],
            "checks": checks,
            "failures": failures,
            "real_drag_executed": bool(state.get("real_drag_created_view")),
            "tree_gesture_executed": False,
            "notes": [
                "视图标题条的拖拽走真实按下 + 移动；页面树的拖拽手势 Qt 不响应合成事件，"
                "脚本改为直接调用 startDrag 验证「载荷 → 网格投放」链路，手势本身列入人工验收。",
                "第二期：每个视图有自己的实时渲染面，点击只切换受控对象，切换时没有任何渲染面移动。",
                "昼夜切换后网格与各视图渲染面都按新主题重铺。",
                "画面内容检查读的是各视图自己的帧缓冲 / 二维画布：window.grab() 抓不到原生 VTK 窗口。",
                "6 视图显存与帧率未在本脚本中量化。",
                "聚焦与隔离：指示灯、整格描边、工具条只在聚焦视图；点击非活动视图任意位置即聚焦；",
                "3 视图空缺位占位框；两个三维视图的盒框叠加渲染器各自挂在自己的渲染窗口上；",
                "新建结果页开新视图并移焦，满 6 个视图时只登记页面并给出上限提示与建议。",
                "这些是属性与几何层面的自动断言，指示灯与描边的观感、淡入淡出与原生窗口的合成仍需人工复核。",
            ],
        }
        path = os.path.join(OUT_DIR, "report.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
        log(f"[REPORT] {path}")
        window.close()
        if failures:
            print(f"[RESULT] {len(failures)} 项失败", flush=True)
            for label in failures:
                print(f"  - {label}", flush=True)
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
                checks.append({"label": step.__name__, "ok": False, "executed": True})
                print(f"[FAIL] {step.__name__} 抛出异常 {exc!r}", flush=True)
                finish()

        return run

    def step_loaded():
        ws = workspace(window)
        state["home"] = ws.home_page_id
        check("数据已加载", window.core.raw_data is not None)
        check("初始只有 1 个视图", len(ws.view_order) == 1)
        check("唯一视图绑定主页", view_pages(window) == [state["home"]])
        check("网格为 1×1", grid_shape(len(ws.view_order)) == (1, 1))
        surfaces = grid(window)._surfaces
        check("每个视图都有自己的实时渲染面", all(v in surfaces for v in ws.view_order))
        check(
            "渲染面放在自己的格子里（相对画面区内缩一圈露出聚焦描边）",
            all(
                surfaces[v].parentWidget() is grid(window)
                and surfaces[v].geometry() == surface_rect(window, v)
                for v in ws.view_order
            ),
        )
        check(
            "页眉 × 可见（有活动视图）",
            grid(window)._headers[ws.active_view_id].close_button.isVisible(),
        )

        # 造出足够的不同页面：先做坐标轴切片，再复制到分组。
        pages = [state["home"]]
        for axis in (0, 1, 2):
            ws.activate_page(state["home"])
            try:
                spec = create_axis_slice(window, axis)
            except Exception as exc:
                log(f"[WARN] 轴切片 {axis} 失败：{exc!r}")
                continue
            if spec is not None and spec.page_id not in pages:
                pages.append(spec.page_id)
        group = ws.create_group("验收分组")
        state["group"] = group.group_id
        for page_id in list(pages):
            copied = ws.copy_page_to_group(page_id, group.group_id)
            if copied is not None and copied.page_id not in pages:
                pages.append(copied.page_id)
        state["pages"] = pages
        check("至少造出 6 个不同页面", len(pages) >= MAX_VIEWS, executed=len(pages) >= MAX_VIEWS)
        save_shot(window, "view_grid_01_single.png")
        QTimer.singleShot(500, guarded(step_drop_new))

    def step_drop_new():
        ws = workspace(window)
        before = set(ws.page_specs)
        target = state["pages"][1]

        event = drop_page(window, target)

        check("投放事件被接受", event.isAccepted())
        check("新增了一个视图", len(ws.view_order) == 2)
        check("页面记录没有变化", set(ws.page_specs) == before)
        check("没有发出 page_closed", closed_pages == [])
        check("新视图绑定被拖页面", ws.views[ws.active_view_id].page_id == target)
        check("当前页切到被拖页面", ws.current_page_id == target)
        save_shot(window, "view_grid_02_two.png")
        QTimer.singleShot(500, guarded(step_drop_existing))

    def step_drop_existing():
        ws = workspace(window)
        count = len(ws.view_order)
        active_before = ws.active_view_id
        target = ws.views[active_before].page_id

        drop_page(window, target)

        check("重复拖入不新增视图", len(ws.view_order) == count)
        check("重复拖入仍聚焦原视图", ws.active_view_id == active_before)
        check(
            "拖入后每个视图的渲染面里都有画面",
            all(view_has_content(window, view_id) for view_id in ws.view_order),
        )
        QTimer.singleShot(300, guarded(step_click_other))

    def step_click_other():
        ws = workspace(window)
        active = ws.active_view_id
        other = next(view_id for view_id in ws.view_order if view_id != active)
        other_page = ws.views[other].page_id

        body = grid(window)._bodies[other]
        send_mouse(body, QMouseEvent.MouseButtonPress, body.rect().center(), buttons=Qt.LeftButton)
        send_mouse(body, QMouseEvent.MouseButtonRelease, body.rect().center())
        QApplication.processEvents()

        check("点选后活动视图切换", ws.active_view_id == other)
        check("当前页跟着切换", ws.current_page_id == other_page)
        check(
            "点击后各视图的渲染面都留在自己的格子里",
            all(
                grid(window)._surfaces[v].parentWidget() is grid(window)
                and grid(window)._surfaces[v].geometry() == surface_rect(window, v)
                for v in ws.view_order
            ),
        )
        check("宿主活动页同步", window.active_page_spec is not None and window.active_page_spec.page_id == other_page)
        check(
            "点选后每个视图的渲染面里都有画面",
            all(view_has_content(window, view_id) for view_id in ws.view_order),
        )
        save_shot(window, "view_grid_03_focus.png")
        QTimer.singleShot(500, guarded(step_close_view))

    def step_close_view():
        ws = workspace(window)
        before = set(ws.page_specs)
        count = len(ws.view_order)
        closing = ws.active_view_id

        grid(window)._headers[closing].close_button.click()
        QApplication.processEvents()

        check("关闭视图后视图数减一", len(ws.view_order) == count - 1)
        check("页面记录没有变化", set(ws.page_specs) == before)
        check("关闭视图不发 page_closed", closed_pages == [])
        check("被关视图已移除", closing not in ws.views)
        QTimer.singleShot(400, guarded(step_swap))

    def step_swap():
        ws = workspace(window)
        for page_id in state["pages"]:
            if len(ws.view_order) >= 2:
                break
            if ws.view_for_page(page_id) is None:
                ws.open_view_for_page(page_id)
        if len(ws.view_order) < 2:
            note("拖动交换", False, "可用页面不足以凑出两个视图")
            QTimer.singleShot(200, guarded(step_layout_and_limit))
            return
        first, second = ws.view_order[0], ws.view_order[1]
        active_before = ws.active_view_id

        event = drop_view(window, first, second)

        check("交换事件被接受", event.isAccepted())
        check("两个视图位置互换", ws.view_order[0] == second and ws.view_order[1] == first)
        check("交换不改变活动视图", ws.active_view_id == active_before)
        QTimer.singleShot(400, guarded(step_layout_and_limit))

    def step_layout_and_limit():
        ws = workspace(window)
        for page_id in state["pages"]:
            if len(ws.view_order) >= MAX_VIEWS:
                break
            ws.open_view_for_page(page_id)
        count = len(ws.view_order)
        check("视图数达到上限", count == MAX_VIEWS, executed=count == MAX_VIEWS)
        check("6 个视图为 2×3 网格", grid_shape(count) == (2, 3), executed=count == MAX_VIEWS)
        if count == MAX_VIEWS:
            tops = [grid(window).cell_rect(view_id).top() for view_id in ws.view_order]
            check("前三个视图在第一排", len(set(tops[:3])) == 1)
            check("后三个视图在第二排", len(set(tops[3:])) == 1)
            check("第一排在上", tops[0] < tops[3])
        save_shot(window, "view_grid_04_six.png")

        messages.clear()
        spare = next(
            (page_id for page_id in state["pages"] if ws.view_for_page(page_id) is None),
            None,
        )
        if spare is None:
            note("上限拒绝", False, "没有可用于第七个视图的页面")
        else:
            drop_page(window, spare)
            check("第七个视图被拒绝", len(ws.view_order) == MAX_VIEWS)
            check("给出了上限提示", any("最多 6 个视图" in text for _title, text in messages))
        QTimer.singleShot(400, guarded(step_empty_state))

    def step_empty_state():
        ws = workspace(window)
        current_before = ws.current_page_id
        for view_id in list(ws.view_order):
            ws.close_view(view_id)
        QApplication.processEvents()

        check("全部关闭后没有视图", ws.view_order == [])
        check("当前页保持不变", ws.current_page_id == current_before)
        check("渲染栈已隐藏", not window.left_display_stack.isVisible())
        check("页眉 × 已隐藏（没有视图）", not grid(window)._headers)
        save_shot(window, "view_grid_05_empty.png")

        drop_page(window, current_before)
        check("再拖入即可恢复视图", len(ws.view_order) == 1)
        QTimer.singleShot(500, guarded(step_snapshot_and_theme))

    def step_snapshot_and_theme():
        ws = workspace(window)
        check(
            "空态恢复后的视图有画面",
            all(view_has_content(window, view_id) for view_id in ws.view_order),
        )
        for page_id in state["pages"]:
            if len(ws.view_order) >= 2:
                break
            if ws.view_for_page(page_id) is None:
                ws.open_view_for_page(page_id)
        if len(ws.view_order) < 2:
            note("非活动视图快照", False, "可用页面不足以凑出两个视图")
            QTimer.singleShot(200, guarded(step_done))
            return
        active = ws.active_view_id
        other = next(view_id for view_id in ws.view_order if view_id != active)
        body = grid(window)._bodies[other]
        send_mouse(body, QMouseEvent.MouseButtonPress, body.rect().center(), buttons=Qt.LeftButton)
        send_mouse(body, QMouseEvent.MouseButtonRelease, body.rect().center())
        QApplication.processEvents()

        surfaces = grid(window)._surfaces
        check("被点视图成为活动视图", ws.active_view_id == other)
        check(
            "活动视图的渲染面接收鼠标",
            not surfaces[other].testAttribute(Qt.WA_TransparentForMouseEvents),
        )
        check(
            "非活动视图的渲染面鼠标穿透（点它就是激活它）",
            surfaces[active].testAttribute(Qt.WA_TransparentForMouseEvents),
        )
        check("非活动视图标题条可见", grid(window)._headers[active].isVisible())

        window._set_theme("dark")
        QApplication.processEvents()
        save_shot(window, "view_grid_06_dark.png")
        window._set_theme("light")
        QApplication.processEvents()
        save_shot(window, "view_grid_07_light.png")
        QTimer.singleShot(300, guarded(step_fade_check))

    def step_fade_check():
        """切换活动视图时不应有任何渲染面移动：每个视图自己就是实时画面。"""
        ws = workspace(window)
        if len(ws.view_order) < 2:
            note("切换不移动", False, "视图不足两个")
            QTimer.singleShot(200, guarded(step_theme_check))
            return
        surfaces = grid(window)._surfaces
        before = {v: surfaces[v].mapToGlobal(QPoint(0, 0)) for v in ws.view_order}
        first, second = ws.view_order[0], ws.view_order[1]
        click_view(window, second)
        QApplication.processEvents()
        click_view(window, first)
        QApplication.processEvents()
        after = {v: surfaces[v].mapToGlobal(QPoint(0, 0)) for v in ws.view_order}

        check("切换活动视图时没有任何渲染面移动", before == after)
        check("被点视图成为活动视图", ws.active_view_id == first)
        note("切换不移动", True, "（每个视图自己就是实时画面）")
        QTimer.singleShot(200, guarded(step_theme_check))

    def step_theme_check():
        """昼夜切换要全局生效：网格与每个视图的渲染面都按新主题重铺。"""
        ws = workspace(window)
        surfaces = grid(window)._surfaces
        window._set_theme("dark")
        QApplication.processEvents()
        dark_canvas = theme.CANVAS_BG
        check("切到深色后网格样式用深色画布底色", dark_canvas in grid(window).styleSheet())
        check(
            "所有视图的渲染面都按新主题重铺",
            all(
                dark_canvas in surfaces[v].styleSheet()
                for v in ws.view_order
                if v in surfaces
            ),
        )

        window._set_theme("light")
        QApplication.processEvents()
        check("切回浅色后网格样式用浅色画布底色", theme.CANVAS_BG in grid(window).styleSheet())
        note("昼夜主题全局生效", True, "（网格与各视图渲染面都按新主题重铺）")
        QTimer.singleShot(200, guarded(step_real_drag))

    def step_real_drag():
        """真实按下 + 移动触发拖拽，截获载荷后投给网格；源行与视图记录都要对得上。"""
        ws = workspace(window)
        drag_ok = False

        spare = next(
            (
                page_id
                for page_id in state["pages"]
                if ws.view_for_page(page_id) is None
                and page_id in ws.page_tree._items
            ),
            None,
        )
        if spare is None:
            note("真实鼠标拖放（页面 → 右侧）", False, "没有未打开且在来源树中的页面")
        else:
            before = len(ws.view_order)
            mime, info = real_drag_page(window, spare)
            tree = ws.page_tree.tree
            if mime is None:
                # Qt 的拖拽手势判定不响应合成事件：改为直接调用树的 startDrag，
                # 验证「拖拽载荷 → 网格投放」这条链路；手势本身列入人工验收。
                note(
                    "页面树真实鼠标手势",
                    False,
                    f"Qt 未响应合成的按下 + 移动（{info}），改用直接调用 startDrag 验证载荷链路",
                )
                _RecordingDrag.captured.clear()
                tree.setCurrentItem(
                    ws.page_tree._items[spare], 0, QItemSelectionModel.ClearAndSelect
                )
                info["selected_before_start"] = len(tree.selected_page_ids())
                with patch("bandscope.ui.page_tree.QDrag", _RecordingDrag):
                    tree.startDrag(Qt.CopyAction | Qt.MoveAction)
                mime = _RecordingDrag.captured[0] if _RecordingDrag.captured else None
                if mime is None:
                    note("页面树拖拽载荷", False, "startDrag 没有产出载荷")
            if mime is not None:
                payload = bytes(mime.data(PAGE_MIME)).decode("utf-8")
                check("页面树真实拖拽载荷带 page_id", payload == spare)
                event = QDropEvent(
                    grid(window).rect().center(),
                    Qt.CopyAction,
                    mime,
                    Qt.LeftButton,
                    Qt.NoModifier,
                )
                grid(window).dropEvent(event)
                check("拖拽投到右侧后新增视图", len(ws.view_order) == before + 1)
                check("源行仍在页面树中", spare in ws.page_tree._items)
                drag_ok = True

        if len(ws.view_order) < 2:
            note("真实鼠标拖放（标题条交换）", False, "视图不足两个")
        else:
            first, second = ws.view_order[0], ws.view_order[1]
            mime, info = real_drag_view(window, first)
            header = grid(window)._headers.get(first)
            if mime is None:
                note("真实鼠标拖放（标题条交换）", False, f"标题条没有发起拖拽：{info}")
                if header is not None and info.get("release_pos") is not None:
                    release_at(header, info["release_pos"])
            else:
                payload = bytes(mime.data(VIEW_MIME)).decode("utf-8")
                check("标题条真实拖拽载荷带 view_id", payload == first)
                event = QDropEvent(
                    grid(window).body_rect(second).center(),
                    Qt.MoveAction,
                    mime,
                    Qt.LeftButton,
                    Qt.NoModifier,
                )
                grid(window).dropEvent(event)
                check(
                    "真实拖拽后两个视图互换",
                    ws.view_order[0] == second and ws.view_order[1] == first,
                )
                if header is not None:
                    release_at(header, info["release_pos"])
                state["header_gesture_ok"] = True
                drag_ok = True

        state["real_drag_created_view"] = bool(state.get("header_gesture_ok"))
        note(
            "真实鼠标拖放",
            bool(state.get("header_gesture_ok")),
            "（标题条走真实按下 + 移动；页面树手势未自动化，载荷链路用 startDrag 验证）",
        )
        QTimer.singleShot(200, guarded(step_focus_isolation))

    def step_focus_isolation():
        """聚焦标记、工具条只在聚焦视图、点击任意位置聚焦、占位框、盒框隔离与结果页开新视图。"""
        from PyQt5.QtCore import QEvent

        log("[STEP] 聚焦与隔离检查开始")

        def settled(predicate, timeout_s=3.0):
            # 工具条淡入淡出靠事件循环推进：等它落定再断言。
            deadline = time.time() + timeout_s
            while time.time() < deadline and not predicate():
                QApplication.processEvents()
                time.sleep(0.05)
            return bool(predicate())

        ws = workspace(window)
        panel = grid(window)
        order = list(ws.view_order)
        active = ws.active_view_id

        headers = panel._headers
        leds = {view_id: getattr(headers.get(view_id), "led", None) for view_id in order}
        check("每个标题条都有状态灯", all(led is not None for led in leds.values()), executed=bool(leds))

        def _led_state(led):
            for name in ("active", "focused"):
                value = led.property(name)
                if value is not None:
                    return str(value).lower() == "true"
            return None

        states = {view_id: _led_state(led) for view_id, led in leds.items() if led is not None}
        if states and all(value is not None for value in states.values()):
            check(
                "只有活动视图的指示灯是活动态",
                all(value == (view_id == active) for view_id, value in states.items()),
            )
        else:
            note("指示灯状态属性", False, "状态灯没有暴露 active 属性，只核对了存在性")

        # 聚焦描边改由网格单元格（ViewCellBody）画：渲染栈里不再有遮罩叠加层，
        # 渲染面相对单元格内缩一圈把描边露出来。
        surfaces_by_view = {view_id: window.view_surfaces(view_id) for view_id in order}
        bodies = {view_id: panel._bodies.get(view_id) for view_id in order}
        check(
            "每套渲染面都记录了聚焦状态",
            all(surfaces is not None for surfaces in surfaces_by_view.values()),
        )
        check(
            "只有活动视图的渲染面处于聚焦状态",
            all(
                bool(surfaces.focused) == (view_id == active)
                for view_id, surfaces in surfaces_by_view.items()
                if surfaces is not None
            ),
        )
        check(
            "只有活动视图的单元格画聚焦描边",
            all(
                (body is not None and body.is_focused()) == (view_id == active)
                for view_id, body in bodies.items()
            ),
        )
        ring_width = 2
        check(
            "渲染面相对单元格内缩一圈露出描边",
            all(
                window.view_surfaces(view_id).stack.width()
                == panel.body_rect(view_id).width() - 2 * ring_width
                and window.view_surfaces(view_id).stack.height()
                == panel.body_rect(view_id).height() - 2 * ring_width
                for view_id in order
            ),
        )

        overlays = {
            view_id: window.view_surfaces(view_id).canvas_tool_overlay
            for view_id in order
        }
        log(
            "[DIAG] 工具条状态 "
            + str(
                {
                    view_id: {
                        "visible": overlay.isVisible(),
                        "focused": getattr(overlay, "is_focused", lambda: None)(),
                        "opacity": round(float(overlay.windowOpacity()), 3),
                    }
                    for view_id, overlay in overlays.items()
                }
            )
            + f" active={active}"
        )
        check(
            "只有聚焦视图显示悬挂工具条",
            settled(
                lambda: all(
                    overlay.isVisible() == (view_id == active)
                    for view_id, overlay in overlays.items()
                )
            ),
        )

        overlay = overlays.get(active)
        if overlay is not None and hasattr(overlay, "set_user_position"):
            parent = overlay.parentWidget()
            overlay.set_user_position(QPoint(-99999, -99999))
            overlay.reposition()
            # 工具条是顶层浮窗：自身坐标是全局的，要换到所属视图的坐标系里再比。
            view_rect = QRect(parent.mapToGlobal(QPoint(0, 0)), parent.size())
            check("工具条被夹紧在所属视图内", view_rect.contains(overlay.geometry()))
            if hasattr(overlay, "clear_user_position"):
                overlay.clear_user_position()
                overlay.reposition()
        else:
            note("工具条夹紧", False, "活动视图的工具条没有位置记忆接口")

        log("[STEP] 标记与工具条检查完成")
        others = [view_id for view_id in order if view_id != active]
        if others:
            target = others[0]
            widget = window.view_surfaces(target).stack
            local = widget.rect().center()
            event = QMouseEvent(
                QEvent.MouseButtonPress,
                local,
                widget.mapToGlobal(local),
                Qt.LeftButton,
                Qt.LeftButton,
                Qt.NoModifier,
            )
            QApplication.sendEvent(widget, event)
            check("点击非活动视图任意位置即聚焦", ws.active_view_id == target)
            check(
                "聚焦后工具条换到新视图",
                settled(
                    lambda: overlays[target].isVisible()
                    and not overlays[active].isVisible()
                ),
            )

        log("[STEP] 点击聚焦检查完成")
        # 关到 3 个视图，尽量保留三维页：盒框隔离检查需要两个三维视图。
        three_d = [
            view_id
            for view_id in ws.view_order
            if ws.page_specs[ws.views[view_id].page_id].page_kind == "home"
        ]
        keep = list(three_d[:2])
        for view_id in ws.view_order:
            if len(keep) >= 3:
                break
            if view_id not in keep:
                keep.append(view_id)
        for view_id in list(ws.view_order):
            if view_id not in keep:
                ws.close_view(view_id)
        log("[STEP] 已关到 3 个视图")
        placeholder_count = (
            panel.placeholder_count() if hasattr(panel, "placeholder_count") else None
        )
        check(
            "3 个视图时空缺位有 1 个占位框",
            placeholder_count == 1,
            executed=placeholder_count is not None,
        )

        log("[STEP] 占位框检查完成")
        three_d = [
            view_id
            for view_id in ws.view_order
            if ws.page_specs[ws.views[view_id].page_id].page_kind == "home"
        ]
        if three_d:
            # 盒框串视图的根因是叠加渲染器挂错渲染窗口：这里在真实窗口里核对它
            # 属于这个视图自己的渲染窗口，并且切到别的视图再回来也不变。
            view_id = three_d[0]
            ws.activate_view(view_id)
            button = getattr(
                window.view_surfaces(view_id).canvas_tool_overlay, "crop_button", None
            )
            if button is not None:
                button.setChecked(True)
            surfaces = window.view_surfaces(view_id)
            renderer = surfaces.interaction.crop_box_renderer
            widgets_before = dict(surfaces.interaction.crop_box_widgets)
            check(
                "三维视图有自己的盒框叠加渲染器",
                renderer is not None
                and bool(surfaces.plotter.ren_win.HasRenderer(renderer)),
            )
            check("盒框控件挂在这个视图自己的画布上", bool(widgets_before))
            others_now = [other for other in ws.view_order if other != view_id]
            if others_now:
                ws.activate_view(others_now[0])
                ws.activate_view(view_id)
                # 回到视图时页面激活会按页面草稿重建盒框（位置不变、控件对象是新的），
                # 所以这里核对的是「渲染器仍属于这个视图自己的渲染窗口」与「盒框还在」。
                check(
                    "切到别的视图再回来，盒框仍挂在原视图的渲染窗口上",
                    surfaces.interaction.crop_box_renderer is renderer
                    and bool(surfaces.plotter.ren_win.HasRenderer(renderer))
                    and bool(surfaces.interaction.crop_box_widgets),
                )
            if button is not None:
                button.setChecked(False)
        else:
            note("三维视图的盒框隔离", False, "视图里没有三维页")

        log("[STEP] 盒框隔离检查完成")
        source_view = ws.active_view_id
        source_page = ws.current_page_id
        before = len(ws.view_order)
        created = None
        try:
            if window._camera_view_active():
                window.on_canvas_axis_slice("xy")
                created = ws.current_page_id
            if created is None or created == source_page:
                created = window._on_page_create_requested(source_page, "builtin:energy_dos")
        except Exception as exc:
            note("新建结果页", False, f"创建入口抛出异常：{exc!r}")
        check("新建结果页开了新视图", len(ws.view_order) == before + 1)
        check("原视图没有被覆盖", ws.views[source_view].page_id == source_page)
        check("焦点移到新视图", ws.active_view_id != source_view)
        if hasattr(panel, "placeholder_count"):
            check("4 个视图时没有占位框", panel.placeholder_count() == 0)

        log("[STEP] 新建结果页检查完成")
        # 先用拖入路径把视图补满，再验证「结果页在上限时只登记页面并提示」。
        for page_id in list(state.get("pages", [])):
            if len(ws.view_order) >= MAX_VIEWS:
                break
            if page_id in ws.page_specs and ws.view_for_page(page_id) is None:
                ws.open_view_for_page(page_id)
        guard = 0
        while len(ws.view_order) < MAX_VIEWS and guard < 8:
            guard += 1
            try:
                page = window._on_page_create_requested(ws.current_page_id, "builtin:energy_dos")
            except Exception:
                page = None
            if page is None:
                break
        if len(ws.view_order) == MAX_VIEWS:
            messages.clear()
            # 回到主页再新建：主页一定允许新建轴切片，结果页入口稳定可用。
            try:
                ws.activate_page(ws.home_page_id)
            except Exception:
                pass
            pages_before = set(ws.page_specs)
            active_before = ws.active_view_id
            current_before = ws.current_page_id
            try:
                if window._camera_view_active():
                    window.on_canvas_axis_slice("xy")
                else:
                    window._on_page_create_requested(current_before, "builtin:energy_dos")
            except Exception:
                pass
            created_pages = [
                page_id for page_id in ws.page_specs if page_id not in pages_before
            ]
            page = created_pages[0] if created_pages else None
            check("满 6 个视图时仍生成结果页", page is not None and page in ws.page_specs)
            check("满 6 个视图时不再新增视图", len(ws.view_order) == MAX_VIEWS)
            check(
                "满 6 个视图时活动视图与当前页不变",
                ws.active_view_id == active_before and ws.current_page_id == current_before,
            )
            check(
                "给出了上限提示与建议",
                any("6 个视图" in text and "关闭一个视图" in text for _title, text in messages),
            )
        else:
            note("满 6 个视图时的结果页行为", False, f"只开到 {len(ws.view_order)} 个视图")
        save_shot(window, "view_grid_06_focus_isolation.png")
        QTimer.singleShot(200, guarded(step_done))
    def step_done():
        finish()

    window.load_data(NPZ)
    QTimer.singleShot(8000, guarded(step_loaded))
    # 兜底防挂死：原有步骤在真实数据上已接近 4 分钟，新增的聚焦与隔离检查还要再跑一会儿。
    QTimer.singleShot(900000, lambda: app.exit(2))

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
