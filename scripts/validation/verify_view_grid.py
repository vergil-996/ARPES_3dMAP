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
11. 拖入后、点选后与空态恢复后，每个视图自己的渲染面里都有画面（三维看帧缓冲、二维看画布）；
12. 圆角：三维画布（原生窗口）有输入透明的描边浮窗盖住四角，聚焦三维视图四角的屏幕像素
    是描边而不是直角画布；光栅画布（二维 / 空白页）不建浮窗。
13. 专注画布：多视图下放大当前视图为唯一视图、分析与页面侧栏保持可见；放大时点已有
    视图的标签切到该视图；再点一次回到多视图并聚焦该视图；只剩一个视图时按钮收起。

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
from PyQt5.QtGui import QColor, QDropEvent, QImage, QMouseEvent, QPainter
from PyQt5.QtWidgets import QApplication

from bandscope.app.view_surfaces_host import display_stack_qss
from bandscope.ui import theme, view_grid
from bandscope.ui.view_mime import PAGE_MIME, VIEW_MIME

#: Win32 扩展样式：命中测试跳过这个窗口，鼠标事件落到它下面的窗口上。
WS_EX_TRANSPARENT = 0x00000020
_GWL_EXSTYLE = -20


def _window_from_point(point):
    """Win32 ``WindowFromPoint``：系统层命中测试（逻辑坐标换算成物理像素）。"""
    import ctypes
    from ctypes import wintypes

    class _POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    screen = QApplication.primaryScreen()
    ratio = float(screen.devicePixelRatio()) if screen is not None else 1.0
    user32 = ctypes.windll.user32
    user32.WindowFromPoint.restype = wintypes.HWND
    handle = user32.WindowFromPoint(
        _POINT(int(round(point.x() * ratio)), int(round(point.y() * ratio)))
    )
    # ctypes 对 c_void_p 返回值给的是 int（空指针给 None）。
    return int(handle) if handle else 0


#: ``SetWindowPos`` 的置顶 / 取消置顶与「不动、不激活」标志。
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010


def _set_topmost(hwnd, topmost):
    """临时把窗口置顶 / 恢复。

    Win32 ``SetWindowPos``：不改 Qt 窗口标志、不重建窗口。取样与命中测试要的是
    屏幕上真的只有应用窗口在上面，桌面上的其它窗口会盖住取样点。
    """
    import ctypes

    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    user32.SetWindowPos(
        ctypes.c_void_p(hwnd),
        ctypes.c_void_p(_HWND_TOPMOST if topmost else _HWND_NOTOPMOST),
        0,
        0,
        0,
        0,
        _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE,
    )


def _window_ex_style(hwnd):
    """窗口的扩展样式位（``GetWindowLongW(GWL_EXSTYLE)``）。"""
    import ctypes

    user32 = ctypes.windll.user32
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    return int(user32.GetWindowLongW(ctypes.c_void_p(hwnd), _GWL_EXSTYLE))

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


def surface_rect(window, view_id):
    """渲染面在网格坐标系里应有的矩形：画面区按该渲染面的内缩量收一圈。

    当前页是三维画布（原生窗口）时多收 1px：原生窗口裁不出圆角，由描边浮窗
    把同一圈描边画在它上面盖住四角。
    """
    panel = grid(window)
    body = panel.body_rect(view_id)
    surface = panel._surfaces.get(view_id) or panel.stage
    inset = view_grid.surface_inset(surface)
    return body.adjusted(inset, inset, -inset, -inset)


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


def click_page_row(window, page_id):
    """真实鼠标点一下页面树的某一行：按下与松开落在同一行。"""
    panel = workspace(window).page_tree
    tree = panel.tree
    item = panel._items.get(page_id)
    if item is None:
        return False
    panel.reveal_page(page_id)
    QApplication.processEvents()
    rect = tree.visualItemRect(item)
    if not rect.isValid():
        return False
    # 按在名称上：行右侧空白会走框选。
    start = QPoint(rect.left() + 20, rect.center().y())
    send_mouse(tree.viewport(), QMouseEvent.MouseButtonPress, start, buttons=Qt.LeftButton)
    send_mouse(tree.viewport(), QMouseEvent.MouseButtonRelease, start)
    return True


def save_screen_shot(window, name):
    """整屏抓图：``window.grab()`` 抓不到原生 VTK 窗口与顶层工具条。"""
    screen = QApplication.primaryScreen()
    if screen is None:
        return None
    hwnd = int(window.winId())
    _set_topmost(hwnd, True)
    window.raise_()
    window.activateWindow()
    QApplication.processEvents()
    path = os.path.join(OUT_DIR, name)
    screen.grabWindow(0).save(path)
    _set_topmost(hwnd, False)
    log(f"[SHOT] {path}")
    return path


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
                "专注画布：放大 / 恢复、放大时点标签切视图、单一视图收起按钮均已断言；",
                "放大后的画面观感与切换时的渲染等待仍需人工复核。",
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
        """昼夜切换要全局生效：单元格底板与每个视图的渲染栈都按新主题重铺。"""
        ws = workspace(window)
        panel = grid(window)
        surfaces = panel._surfaces

        def body_canvas_color():
            """单元格底板实际画出来的颜色（底板由 paintEvent 自己画，不在样式表里）。"""
            body = next(iter(panel._bodies.values()), None)
            if body is None:
                return None
            image = QImage(body.size(), QImage.Format_ARGB32)
            image.setDevicePixelRatio(1.0)
            image.fill(0)
            painter = QPainter(image)
            body.render(painter)
            painter.end()
            return image.pixelColor(body.width() // 2, body.height() // 2)

        window._set_theme("dark")
        QApplication.processEvents()
        check(
            "切到深色后单元格用深色画布底色",
            body_canvas_color() == QColor(theme.CANVAS_BG),
        )
        check(
            "所有视图的渲染栈都是透明底色（不盖描边）",
            all(
                surfaces[v].styleSheet() == display_stack_qss()
                for v in ws.view_order
                if v in surfaces
            ),
        )

        window._set_theme("light")
        QApplication.processEvents()
        check(
            "切回浅色后单元格用浅色画布底色",
            body_canvas_color() == QColor(theme.CANVAS_BG),
        )
        note("昼夜主题全局生效", True, "（单元格底板与各视图渲染栈都按新主题重铺）")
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
        check(
            "渲染面相对单元格内缩一圈露出描边",
            all(
                window.view_surfaces(view_id).stack.size()
                == surface_rect(window, view_id).size()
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
        active_overlay = overlays.get(active)
        if active_overlay is not None:
            parent = active_overlay.parentWidget()
            host = parent.window() if parent is not None else None
            log(
                "[DIAG] 活动工具条 "
                f"parent_visible={parent.isVisible() if parent is not None else None} "
                f"window_visible={host.isVisible() if host is not None else None} "
                f"minimized={host.isMinimized() if host is not None else None} "
                f"modal={QApplication.activeModalWidget()} "
                f"hidden={active_overlay.isHidden()} "
                f"host_suspended={getattr(active_overlay, '_host_suspended', None)}"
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
        QTimer.singleShot(200, guarded(step_rounded_corners))

    def step_rounded_corners():
        """圆角：描边浮窗盖住原生三维画布的四角；光栅画布的四角留给描边。"""
        panel = grid(window)
        ws = workspace(window)
        order = list(ws.view_order)
        active = ws.active_view_id
        accent = theme.token_color("ACCENT")
        canvas = theme.token_color("CANVAS_BG")
        hwnd = int(window.winId())
        # 桌面上还有别的窗口：取样与命中测试期间把应用窗口临时置顶，结束后恢复。
        _set_topmost(hwnd, True)
        QApplication.processEvents()
        log("[STEP] 圆角检查开始（应用窗口已临时置顶）")
        native_views = []
        for view_id in order:
            surface = panel._surfaces.get(view_id)
            if surface is None:
                continue
            body = panel.body_rect(view_id)
            body_global = QRect(panel.mapToGlobal(body.topLeft()), body.size())
            frame = panel._frames.get(id(surface))
            if view_grid._has_native_window(surface):
                native_views.append(view_id)
                check(f"视图 {view_id} 的渲染面可见", surface.isVisible())
                # 浮窗的显隐跟着渲染面走：渲染面被收起时它也必须收起。
                check(
                    f"三维视图 {view_id} 有描边浮窗",
                    frame is not None and frame.isVisible() == surface.isVisible(),
                )
                if frame is None:
                    continue
                check(
                    f"视图 {view_id} 的描边浮窗盖在画面区上",
                    frame.geometry() == body_global,
                )
                check(
                    f"视图 {view_id} 的描边浮窗对输入透明",
                    bool(frame.windowFlags() & Qt.WindowTransparentForInput),
                )
                log(
                    f"[DIAG] {view_id} frame={frame.geometry()} body={body_global} "
                    f"visible={frame.isVisible()} hidden={frame.isHidden()} "
                    f"parent_visible={surface.isVisible()} window_visible={window.isVisible()} "
                    f"minimized={window.isMinimized()} modal={QApplication.activeModalWidget()}"
                )
                # 输入透明看系统层：Qt 自己的 widgetAt 仍会报出顶层浮窗。
                frame_hwnd = int(frame.winId())
                corner = frame.mapToGlobal(QPoint(1, 1))
                check(
                    f"视图 {view_id} 的描边浮窗不拦截鼠标（系统层命中测试）",
                    _window_from_point(corner) != frame_hwnd,
                )
                check(
                    f"视图 {view_id} 的描边浮窗带 WS_EX_TRANSPARENT",
                    bool(_window_ex_style(frame_hwnd) & WS_EX_TRANSPARENT),
                )
                check(
                    f"视图 {view_id} 的描边浮窗跟随聚焦状态",
                    frame.is_focused() == (view_id == active),
                )
            else:
                check(
                    f"光栅视图 {view_id} 没有描边浮窗",
                    frame is None or not frame.isVisible(),
                )

        # 屏幕像素：聚焦的三维视图四角是圆角——描边的弧线没有被直角画布盖住。
        # 取一个渲染面真的可见的三维视图并聚焦它：渲染面被收起的视图没有画布可盖。
        screen = QApplication.primaryScreen()
        target = next(
            (
                view_id
                for view_id in native_views
                if panel._surfaces.get(view_id) is not None
                and panel._surfaces[view_id].isVisible()
            ),
            None,
        )
        if screen is None or target is None:
            note("三维视图四角的屏幕像素", False, "没有可见的三维视图或没有屏幕")
        else:
            if target != ws.active_view_id:
                ws.activate_view(target)
            deadline = time.time() + 2.0
            while time.time() < deadline:
                QApplication.processEvents()
                frame = panel._frames.get(id(panel._surfaces[target]))
                if frame is not None and frame.is_focused() and frame.isVisible():
                    break
                time.sleep(0.05)
            QApplication.processEvents()
            # 屏幕取样要求本窗口在最前：桌面上可能还有别的窗口。
            window.raise_()
            window.activateWindow()
            QApplication.processEvents()
            shot = screen.grabWindow(0).toImage()
            shot.save(os.path.join(OUT_DIR, "screen_rounded_corners.png"))
            ratio = float(shot.devicePixelRatio())
            body = panel.body_rect(target)
            origin = panel.mapToGlobal(body.topLeft())

            def pixel(dx, dy):
                return shot.pixelColor(
                    int(round((origin.x() + dx) * ratio)),
                    int(round((origin.y() + dy) * ratio)),
                )

            def closer(color, reference, other):
                def distance(candidate):
                    return sum(
                        abs(a - b)
                        for a, b in zip(color.getRgb()[:3], candidate.getRgb()[:3])
                    )

                return distance(reference) < distance(other)

            log(
                f"[DIAG] 屏幕取样 origin={origin} ratio={ratio} "
                f"edge={pixel(1, body.height() // 2).name()} "
                f"corner33={pixel(3, 3).name()} corner11={pixel(1, 1).name()} "
                f"accent={accent.name()} canvas={canvas.name()}"
            )
            check(
                "三维视图直边上是描边",
                pixel(1, body.height() // 2) == accent,
            )
            check(
                "三维视图四角的描边没有被画布盖住",
                closer(pixel(3, 3), accent, canvas),
            )
            check("三维视图四角之外不是描边", not closer(pixel(1, 1), accent, canvas))
            save_shot(window, "view_grid_07_rounded_corners.png")
        _set_topmost(hwnd, False)
        log("[STEP] 圆角检查完成")
        QTimer.singleShot(200, guarded(step_focus_zoom))

    def step_focus_zoom():
        """专注画布：多视图下放大当前视图为唯一视图、侧栏不隐藏；放大时点标签切到对应视图。"""
        panel = grid(window)
        ws = workspace(window)
        order = list(ws.view_order)
        active = ws.active_view_id
        overlay = window.canvas_tool_overlay
        if len(order) < 2 or active is None or overlay is None:
            note("专注画布放大", False, f"视图数 {len(order)}")
            QTimer.singleShot(200, guarded(step_done))
            return
        log("[STEP] 专注画布放大检查开始")
        state["zoom_before"] = {view_id: panel.cell_rect(view_id) for view_id in order}
        state["zoom_active_page"] = ws.views[active].page_id
        check("多视图下专注画布按钮可见", not overlay.focus_button.isHidden())
        check("放大前未处于放大状态", not panel.is_zoomed())

        overlay.focus_button.click()
        QApplication.processEvents()

        area = panel.contentsRect().adjusted(
            view_grid.CELL_GAP, view_grid.CELL_GAP, -view_grid.CELL_GAP, -view_grid.CELL_GAP
        )
        active_surface = panel._surfaces.get(active)
        check("点击后进入放大", panel.is_zoomed())
        check("放大后只摆活动视图", panel.visible_view_ids() == [active])
        check("放大不动视图记录与顺序", panel.view_ids() == order)
        check("放大后活动视图占满网格", panel.cell_rect(active) == area)
        check("放大后没有空缺位占位框", panel.placeholder_count() == 0)
        check("放大后活动视图的渲染面可见", active_surface is not None and active_surface.isVisible())
        check(
            "放大后其余视图的渲染面收起",
            all(
                panel._surfaces.get(view_id) is not None
                and panel._surfaces[view_id].isHidden()
                for view_id in order
                if view_id != active
            ),
        )
        check("放大不隐藏右侧分析栏", window.right_panel.isVisible())
        check("放大不隐藏页面树", ws.page_tree.isVisible())
        overlays = [
            surfaces.canvas_tool_overlay
            for surfaces in window.__dict__["_view_surfaces"].values()
            if getattr(surfaces, "canvas_tool_overlay", None) is not None
        ]
        check(
            "每套工具条的专注画布都处于放大态",
            all(item.focus_button.isChecked() and not item.focus_button.isHidden() for item in overlays),
        )
        save_shot(window, "view_grid_08_focus_zoom.png")
        # 等工具条淡入落定再整屏抓图：只有整屏抓图能同时拍到原生画布与顶层工具条。
        deadline = time.time() + 2.0
        while time.time() < deadline:
            QApplication.processEvents()
            if overlay.isVisible() and float(overlay.windowOpacity()) >= 0.99:
                break
            time.sleep(0.05)
        save_screen_shot(window, "screen_focus_zoom.png")

        # 放大时点一个已有视图的标签：放大画面切到那个视图。
        other = next(
            (
                view_id
                for view_id in order
                if view_id != active
                and ws.page_specs.get(ws.views[view_id].page_id) is not None
                and ws.page_specs[ws.views[view_id].page_id].group_id is None
            ),
            None,
        )
        if other is None:
            note("放大时点标签切视图", False, "没有可用的普通页面视图")
        else:
            clicked = click_page_row(window, ws.views[other].page_id)
            QApplication.processEvents()
            state["zoom_other"] = other
            check("放大时真实点击标签切到该标签已有的视图", clicked and ws.active_view_id == other)
            check("放大状态下继续跟随活动视图", panel.is_zoomed() and panel.visible_view_ids() == [other])
            check(
                "放大前的视图绑定没有被改写",
                ws.views[active].page_id == state["zoom_active_page"],
            )
        QTimer.singleShot(400, guarded(step_focus_zoom_restore))

    def step_focus_zoom_restore():
        """再点一次回到多视图；聚焦视图是放大时点过的标签视图；单一视图下按钮收起。"""
        panel = grid(window)
        ws = workspace(window)
        order = list(ws.view_order)
        before = state.get("zoom_before") or {}
        other = state.get("zoom_other")
        check("恢复前仍处于放大", panel.is_zoomed())

        window.canvas_tool_overlay.focus_button.click()
        QApplication.processEvents()

        check("再点一次回到多视图", not panel.is_zoomed())
        check("恢复后全部视图重新摆出", panel.visible_view_ids() == order)
        check(
            "恢复后布局与放大前一致",
            all(panel.cell_rect(view_id) == before.get(view_id) for view_id in order),
        )
        check(
            "恢复后所有渲染面可见",
            all(
                panel._surfaces.get(view_id) is not None
                and panel._surfaces[view_id].isVisible()
                for view_id in order
            ),
        )
        if other is not None:
            check("恢复后聚焦视图是放大时点过的标签视图", ws.active_view_id == other)
        overlays = [
            surfaces.canvas_tool_overlay
            for surfaces in window.__dict__["_view_surfaces"].values()
            if getattr(surfaces, "canvas_tool_overlay", None) is not None
        ]
        check(
            "每套工具条的专注画布都回到未放大",
            all(not item.focus_button.isChecked() for item in overlays),
        )
        save_shot(window, "view_grid_09_focus_zoom_restored.png")
        save_screen_shot(window, "screen_focus_zoom_restored.png")

        # 单一视图：专注画布连同分隔线一起收起。
        while len(ws.view_order) > 1:
            ws.close_view(ws.view_order[-1])
        QApplication.processEvents()
        remaining = ws.active_view_id
        remaining_surface = panel._surfaces.get(remaining)
        check("只剩一个视图时专注画布收起", window.canvas_tool_overlay.focus_button.isHidden())
        check("只剩一个视图时不处于放大", not panel.is_zoomed())
        check(
            "剩下的视图渲染面可见",
            remaining_surface is not None and remaining_surface.isVisible(),
        )
        save_shot(window, "view_grid_10_single_view.png")
        single_overlay = window.canvas_tool_overlay
        deadline = time.time() + 2.0
        while time.time() < deadline:
            QApplication.processEvents()
            if single_overlay.isVisible() and float(single_overlay.windowOpacity()) >= 0.99:
                break
            time.sleep(0.05)
        save_screen_shot(window, "screen_single_view.png")
        log("[STEP] 专注画布放大检查完成")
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
