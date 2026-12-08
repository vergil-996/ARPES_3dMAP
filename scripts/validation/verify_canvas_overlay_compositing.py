# -*- coding: utf-8 -*-
"""悬浮工具条顶层透明浮窗化与 2D 画布分数 DPI 重绘的真实窗口像素级验收。

验证点：
1. 结构：工具条与框选次级栏是 Qt.Tool | FramelessWindowHint 顶层透明浮窗，
   没有任何 widget / 原生窗口遮罩；二维画布不再是原生子窗口（兄弟传染已解除）。
2. 2D 与 3D 视图、深浅双主题下：浮窗圆角外 alpha 为 0（无灰边、无方角），
   圆角边缘存在半透明像素（8-bit 抗锯齿，不是 1-bit 遮罩硬裁剪），内部完全不透明。
3. 2D 切片页连续拖动工具条：拖动期间二维画布 paintEvent 触发次数为 0，
   拖动前后二维画布像素完全一致（无白线、无残影）。
4. 折叠 / 展开切片定位器、收起右键菜单后，二维画布局部重绘不留白线。
5. 窗口联动：主窗口移动 / 缩放时浮窗实时贴合；最小化隐藏、还原恢复；
   模态对话框打开时浮窗不压在上层。
6. 多视图：只有聚焦视图显示工具条，聚焦后 windowOpacity 落定为 1.0。

像素口径：工具条与次级栏是独立顶层窗口，window.grab() 抓不到它们在屏幕上的合成结果；
同时桌面上可能有别的程序遮挡，所以本脚本的像素断言一律读 Qt 自己渲染的控件抓图
（QWidget.grab()，不受遮挡影响）：浮窗看 alpha 通道，二维画布看整幅像素。
桌面截屏只作为给维护者看的附件保存，不参与断言。

分数 DPI：脚本按当前进程的 QT_SCALE_FACTOR 运行，报告记录实际屏幕像素比；
125% / 150% / 156.25% 需要分别以对应环境变量各跑一遍。

用法: .venv/Scripts/python.exe scripts/validation/verify_canvas_overlay_compositing.py [npz路径]
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "windows" if sys.platform == "win32" else "xcb")
_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-overlay-compositing-")
os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(Path(_SANDBOX.name) / "extensions")

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QEvent, QObject, QPoint, QRect, QSettings, Qt, QTimer
from PyQt5.QtGui import QContextMenuEvent, QImage, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog, QMenu

QSettings.setDefaultFormat(QSettings.IniFormat)
for _scope in (QSettings.UserScope, QSettings.SystemScope):
    QSettings.setPath(QSettings.IniFormat, _scope, _SANDBOX.name)

import numpy as np

#: 工具条与次级栏的圆角半径（逻辑像素），与 bandscope/ui/canvas_overlay.py 一致。
CORNER_RADIUS = 7
#: 圆角外允许的抗锯齿余量（设备像素）。
AA_MARGIN = 1.5


class _NullUpdateController:
    def __init__(self, *args, **kwargs):
        pass

    def check_automatically(self):
        pass

    def shutdown(self, **kwargs):
        pass


class _PaintCounter(QObject):
    """统计某个控件收到的 QEvent.Paint 次数。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.count = 0

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Paint:
            self.count += 1
        return False


def wait_for(predicate, description, timeout=90, settle_ms=250):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        QApplication.processEvents()
        if predicate():
            if settle_ms:
                QTest.qWait(settle_ms)
            return
        QTest.qWait(150)
    raise AssertionError(f"等待{description}超时")


def settle(ms=300):
    QApplication.processEvents()
    QTest.qWait(ms)
    QApplication.processEvents()


def send_mouse(widget, kind, local, global_pos, *, button=Qt.LeftButton, buttons=Qt.LeftButton):
    event = QMouseEvent(kind, local, global_pos, button, buttons, Qt.NoModifier)
    QApplication.sendEvent(widget, event)
    QApplication.processEvents()


def drag_toolbar(overlay, delta, steps=14):
    """用合成鼠标事件按住拖动把手连续拖动工具条。"""
    handle = overlay.drag_handle
    local = QPoint(handle.width() // 2, handle.height() // 2)
    start = handle.mapToGlobal(local)
    send_mouse(handle, QEvent.MouseButtonPress, local, start)
    for index in range(1, steps + 1):
        point = start + QPoint(delta.x() * index // steps, delta.y() * index // steps)
        send_mouse(handle, QEvent.MouseMove, local, point, button=Qt.NoButton)
    send_mouse(handle, QEvent.MouseButtonRelease, local, start + delta, buttons=Qt.NoButton)


def image_to_array(image):
    image = image.convertToFormat(QImage.Format_RGBA8888)
    width, height = image.width(), image.height()
    bits = image.bits()
    bits.setsize(image.byteCount())
    array = np.frombuffer(bits, dtype=np.uint8).reshape(height, image.bytesPerLine() // 4, 4)
    return np.array(array[:, :width], copy=True)


def grab_array(widget):
    """Qt 自己渲染的控件像素（RGBA），不受桌面遮挡与其它窗口影响。"""
    return image_to_array(widget.grab().toImage())


def rounded_rect_field(shape, rect, radius):
    """每个像素中心到圆角矩形边界的带符号距离（> 0 在外，<= 0 在内）。"""
    height, width = shape
    ys, xs = np.mgrid[0:height, 0:width]
    px = xs + 0.5
    py = ys + 0.5
    x0, y0, x1, y1 = rect
    cx = np.clip(px, x0 + radius, x1 - radius)
    cy = np.clip(py, y0 + radius, y1 - radius)
    return np.hypot(px - cx, py - cy) - radius


def analyze_alpha(widget):
    """浮窗自身的 alpha 通道：圆角外必须全透明，边缘有半透明抗锯齿，内部不透明。"""
    array = grab_array(widget)
    height, width = array.shape[:2]
    scale = width / max(1, widget.width())
    half = 0.5 * scale
    field = rounded_rect_field(
        (height, width),
        (half, half, width - half, height - half),
        CORNER_RADIUS * scale,
    )
    alpha = array[..., 3]
    outside = field > half + AA_MARGIN
    inside = field < -(half + AA_MARGIN)
    return {
        "size": [width, height],
        "outside_opaque": int(np.count_nonzero((alpha > 0) & outside)),
        "outside_pixels": int(np.count_nonzero(outside)),
        "corner_alpha": [
            int(alpha[0, 0]),
            int(alpha[0, width - 1]),
            int(alpha[height - 1, 0]),
            int(alpha[height - 1, width - 1]),
        ],
        "inside_min_alpha": int(alpha[inside].min()) if inside.any() else 0,
        "semi_transparent": int(np.count_nonzero((alpha > 0) & (alpha < 255))),
    }


def window_z_order():
    """可见顶层窗口的 HWND 列表（按 z 序，最上面在前）；非 Windows 返回 None。"""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    order = []

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            order.append(int(hwnd))
        return True

    user32.EnumWindows(
        ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(callback), 0
    )
    return order


def count_pure_white(array):
    return int(np.count_nonzero(np.all(array[..., :3] == 255, axis=2)))


def diff_pixels(first, second):
    if first.shape != second.shape:
        return -1
    return int(np.count_nonzero(np.any(first != second, axis=2)))


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", nargs="?", type=Path, default=REPO_ROOT / ".local/data/WSe2_step.npz")
    parser.add_argument(
        "--output-dir", type=Path, default=REPO_ROOT / ".local/outputs/canvas-overlay-compositing"
    )
    parser.add_argument("--hold", action="store_true")
    args = parser.parse_args()
    if not args.data.is_file():
        parser.error(f"数据文件不存在：{args.data}")
    args.output_dir.mkdir(parents=True, exist_ok=True)

    import bandscope.app.refactored_app as refactored_app

    refactored_app.UpdateController = _NullUpdateController
    app = QApplication.instance() or QApplication(sys.argv)
    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *_args: None
    window.resize(1280, 800)
    window.move(60, 60)
    window.show()
    window.raise_()
    window.activateWindow()
    settle(500)

    results = []
    screenshots = []

    def record(name, ok, detail=""):
        results.append({"item": name, "ok": bool(ok), "detail": str(detail)})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}  {detail}", flush=True)

    def note(name, detail=""):
        """只记录观察、不计入失败：属于宿主既有流程的行为。"""
        results.append({"item": name, "ok": True, "note": True, "detail": str(detail)})
        print(f"[NOTE] {name}  {detail}", flush=True)

    def wait_until(predicate, timeout_s=5.0, step_ms=200):
        deadline = time.perf_counter() + timeout_s
        while time.perf_counter() < deadline:
            if predicate():
                return True
            settle(step_ms)
        return bool(predicate())

    def ensure_toolbar_focused(overlay, attempts=8):
        """宿主切页 / 换视图后可能把工具条失焦（既有流程）：重试到稳定聚焦。"""
        for _ in range(attempts):
            overlay.set_focused(True, animate=False)
            settle(250)
            if overlay.isVisible() and overlay.is_focused():
                return True
        return False

    def save_pixmap(name, pixmap):
        path = args.output_dir / name
        pixmap.save(str(path))
        screenshots.append(path.name)
        print(f"[capture] {path}", flush=True)

    def save_desktop(name):
        """桌面截屏只作附件：桌面上可能有别的程序遮挡，不参与断言。"""
        screen = QApplication.screenAt(window.mapToGlobal(window.rect().center()))
        screen = screen or QApplication.primaryScreen()
        if screen is None:
            return
        save_pixmap(name, screen.grabWindow(0))

    def structure_checks(tag, surfaces):
        overlay = surfaces.canvas_tool_overlay
        panel = overlay.selection_panel
        window_handle = overlay.windowHandle()
        record(
            f"{tag}：工具条是顶层无边框透明浮窗且没有硬裁剪",
            overlay.windowType() == Qt.Tool
            and bool(overlay.windowFlags() & Qt.FramelessWindowHint)
            and overlay.testAttribute(Qt.WA_TranslucentBackground)
            and overlay.testAttribute(Qt.WA_ShowWithoutActivating)
            and overlay.mask().isEmpty()
            and (window_handle is None or window_handle.mask().isEmpty()),
            f"type={overlay.windowType()}, mask={overlay.mask().isEmpty()}",
        )
        record(
            f"{tag}：框选次级栏是顶层无边框透明浮窗且没有硬裁剪",
            panel.windowType() == Qt.Tool
            and bool(panel.windowFlags() & Qt.FramelessWindowHint)
            and panel.testAttribute(Qt.WA_TranslucentBackground)
            and panel.mask().isEmpty(),
            f"type={panel.windowType()}",
        )

    def shape_checks(tag, surfaces):
        overlay = surfaces.canvas_tool_overlay
        ensure_toolbar_focused(overlay)
        report = analyze_alpha(overlay)
        save_pixmap(f"{tag}-toolbar.png", overlay.grab())
        record(
            f"{tag}：工具条圆角外完全透明（无灰边、无方角）",
            report["outside_opaque"] == 0 and not any(report["corner_alpha"]),
            f"圆角外不透明像素={report['outside_opaque']}/{report['outside_pixels']}, "
            f"四角 alpha={report['corner_alpha']}",
        )
        record(
            f"{tag}：工具条圆角边缘是 8-bit 抗锯齿",
            report["semi_transparent"] > 0,
            f"半透明像素={report['semi_transparent']}",
        )
        record(
            f"{tag}：工具条内部完全不透明",
            report["inside_min_alpha"] == 255,
            f"内部最小 alpha={report['inside_min_alpha']}",
        )

        overlay.set_selection_panel_visible(True)
        settle(250)
        panel = overlay.selection_panel
        if not panel.isVisible():
            record(f"{tag}：框选次级栏可见", False, "展开后仍不可见")
            return
        panel_report = analyze_alpha(panel)
        save_pixmap(f"{tag}-selection-panel.png", panel.grab())
        record(
            f"{tag}：次级栏圆角外完全透明（无灰边、无方角）",
            panel_report["outside_opaque"] == 0 and not any(panel_report["corner_alpha"]),
            f"圆角外不透明像素={panel_report['outside_opaque']}/{panel_report['outside_pixels']}, "
            f"四角 alpha={panel_report['corner_alpha']}",
        )
        record(
            f"{tag}：次级栏圆角边缘是 8-bit 抗锯齿",
            panel_report["semi_transparent"] > 0,
            f"半透明像素={panel_report['semi_transparent']}",
        )
        overlay.set_selection_panel_visible(False)
        settle(200)

    try:
        window.load_data(str(args.data))
        wait_for(
            lambda: (window.current_render_context or {}).get("view") == "3d"
            and window._render_exact_ready,
            "三维就绪",
        )
        surfaces = window.active_surfaces
        overlay = surfaces.canvas_tool_overlay
        note(
            "数据加载后宿主是否已聚焦工具条（多视图流程的既有行为）",
            f"focused={overlay.is_focused()} visible={overlay.isVisible()}",
        )
        record(
            "已开启 AA_DontCreateNativeWidgetSiblings",
            app.testAttribute(Qt.AA_DontCreateNativeWidgetSiblings),
        )
        record(
            "三维画布仍是原生窗口、二维画布已回归普通控件",
            surfaces.plotter.testAttribute(Qt.WA_NativeWindow)
            and not surfaces.canvas_2d.testAttribute(Qt.WA_NativeWindow),
            f"plotter={surfaces.plotter.testAttribute(Qt.WA_NativeWindow)}, "
            f"canvas_2d={surfaces.canvas_2d.testAttribute(Qt.WA_NativeWindow)}",
        )
        structure_checks("3D", surfaces)
        for theme_name in ("light", "dark"):
            window._set_theme(theme_name)
            settle(600)
            shape_checks(f"3D-{theme_name}", surfaces)
        window._set_theme("light")
        settle(400)
        save_desktop("desktop-3d.png")

        # ---------------------------------------------------------- 2D 切片页
        overlay.preset_buttons["xy"].click()
        wait_for(
            lambda: window._render_exact_ready
            and window.left_display_stack.currentWidget() is window.canvas_2d,
            "XY 切片页",
        )
        surfaces = window.active_surfaces
        overlay = surfaces.canvas_tool_overlay
        canvas_2d = surfaces.canvas_2d
        counter = _PaintCounter(canvas_2d)
        canvas_2d.installEventFilter(counter)
        structure_checks("2D", surfaces)
        for theme_name in ("light", "dark"):
            window._set_theme(theme_name)
            settle(600)
            shape_checks(f"2D-{theme_name}", surfaces)
        window._set_theme("light")
        settle(400)

        # 拖动工具条：二维画布零重绘、像素零变化。
        ensure_toolbar_focused(overlay)
        before_drag = grab_array(canvas_2d)
        counter.count = 0
        drag_toolbar(overlay, QPoint(-320, 180))
        settle(250)
        record(
            "2D 拖动工具条期间二维画布零重绘",
            counter.count == 0,
            f"paintEvent={counter.count}",
        )
        after_drag = grab_array(canvas_2d)
        save_pixmap("2d-canvas-after-drag.png", canvas_2d.grab())
        record(
            "2D 拖动后二维画布像素与拖动前完全一致（无白线、无残影）",
            diff_pixels(before_drag, after_drag) == 0,
            f"差异像素={diff_pixels(before_drag, after_drag)}",
        )
        overlay.clear_user_position()
        overlay.reposition()
        settle(200)

        # 切片定位器折叠 / 展开。
        locator = surfaces.slice_locator
        if locator is not None and locator.isVisible():
            baseline = grab_array(canvas_2d)
            baseline_white = count_pure_white(baseline)
            locator.set_collapsed(True)
            settle(500)
            save_pixmap("2d-canvas-locator-collapsed.png", canvas_2d.grab())
            locator.set_collapsed(False)
            settle(500)
            expanded = grab_array(canvas_2d)
            save_pixmap("2d-canvas-locator-expanded.png", canvas_2d.grab())
            record(
                "折叠 / 展开切片定位器后画布没有新增纯白像素",
                count_pure_white(expanded) <= baseline_white,
                f"纯白像素 {baseline_white} -> {count_pure_white(expanded)}",
            )
            record(
                "折叠 / 展开往返后画布像素与之前完全一致",
                diff_pixels(baseline, expanded) == 0,
                f"差异像素={diff_pixels(baseline, expanded)}",
            )
        else:
            record("折叠 / 展开切片定位器", False, "当前页没有可见的切片定位器")

        # 右键菜单收起。
        menu_before = grab_array(canvas_2d)
        menu_before_white = count_pure_white(menu_before)
        # 菜单故意开在工具条正上方：这样 z 序断言才有意义。
        position = canvas_2d.mapFromGlobal(overlay.mapToGlobal(overlay.rect().center()))
        if not canvas_2d.rect().contains(position):
            position = QPoint(canvas_2d.width() // 2, canvas_2d.height() // 2)
        menus = []
        menu_order = {}

        def close_menus():
            # 桌面上有别的程序时本窗口不是活动窗口，activePopupWidget() 会是空的：
            # 改成在顶层窗口里找可见的 QMenu。
            for widget in QApplication.topLevelWidgets():
                if isinstance(widget, QMenu) and widget.isVisible():
                    menus.append(widget)
                    menu_order["order"] = window_z_order()
                    widget.close()

        # 菜单处理函数可能用 exec_() 阻塞：先挂一个定时器负责收菜单，再触发右键。
        QTimer.singleShot(400, close_menus)
        QApplication.sendEvent(
            canvas_2d,
            QContextMenuEvent(
                QContextMenuEvent.Mouse, position, canvas_2d.mapToGlobal(position)
            ),
        )
        settle(600)
        close_menus()
        settle(300)
        record("二维画布右键菜单弹出", bool(menus), f"menus={menus}")
        if menus:
            menu = menus[0]
            order = menu_order.get("order")
            menu_hwnd = int(menu.winId())
            overlay_hwnd = int(overlay.winId())
            overlap = QRect(
                menu.mapToGlobal(QPoint(0, 0)), menu.size()
            ).intersects(QRect(overlay.mapToGlobal(QPoint(0, 0)), overlay.size()))
            if order is not None and menu_hwnd in order and overlay_hwnd in order:
                record(
                    "右键菜单压在悬浮工具条之上",
                    overlap and order.index(menu_hwnd) < order.index(overlay_hwnd),
                    f"overlap={overlap}, menu_z={order.index(menu_hwnd)}, "
                    f"overlay_z={order.index(overlay_hwnd)}",
                )
            else:
                note("右键菜单层级", "读不到窗口 z 序，跳过自动判定")
        menu_after = grab_array(canvas_2d)
        save_pixmap("2d-canvas-after-context-menu.png", canvas_2d.grab())
        record(
            "收起右键菜单后画布没有新增纯白像素",
            count_pure_white(menu_after) <= menu_before_white,
            f"纯白像素 {menu_before_white} -> {count_pure_white(menu_after)}",
        )
        record(
            "收起右键菜单后画布像素与之前完全一致",
            diff_pixels(menu_before, menu_after) == 0,
            f"差异像素={diff_pixels(menu_before, menu_after)}",
        )

        # ---------------------------------------------------------- 窗口联动
        # 宿主在数据加载 / 切页后可能没有重新聚焦工具条（既有流程），
        # 这里重试到稳定聚焦后再验收跟随。
        ensure_toolbar_focused(overlay)
        parent = overlay.parentWidget()
        before_point = parent.mapFromGlobal(overlay.mapToGlobal(QPoint(0, 0)))
        window.move(window.pos() + QPoint(40, 30))
        settle(400)
        after_point = parent.mapFromGlobal(overlay.mapToGlobal(QPoint(0, 0)))
        record(
            "主窗口移动后工具条仍贴在视图同一位置",
            before_point == after_point,
            f"{before_point} -> {after_point}",
        )
        window.resize(window.width() - 120, window.height() - 80)
        settle(600)
        rect = parent.mapFromGlobal(overlay.mapToGlobal(QPoint(0, 0)))
        record(
            "主窗口缩放后工具条仍在所属视图内",
            0 <= rect.x()
            and 0 <= rect.y()
            and rect.x() + overlay.width() <= parent.width()
            and rect.y() + overlay.height() <= parent.height(),
            f"{rect} / 视图 {parent.width()}x{parent.height()}",
        )
        window.showMinimized()
        settle(500)
        minimized_visible = overlay.isVisible()
        window.showNormal()
        settle(600)
        record(
            "主窗口最小化隐藏工具条、还原后恢复",
            (not minimized_visible) and overlay.isVisible() and overlay.is_focused(),
            f"最小化时可见={minimized_visible}",
        )

        dialog = QDialog()
        dialog.setModal(True)
        observed = {}

        def probe():
            QTest.qWait(150)
            observed["modal"] = QApplication.activeModalWidget()
            observed["visible"] = overlay.isVisible()
            dialog.accept()

        QTimer.singleShot(0, probe)
        dialog.exec_()
        settle(400)
        record(
            "模态对话框打开时工具条不压在上层、关闭后恢复",
            observed.get("modal") is dialog and not observed.get("visible") and overlay.isVisible(),
            f"modal={observed.get('modal')}, 期间可见={observed.get('visible')}",
        )

        # ---------------------------------------------------------- 多视图
        workspace = window.left_workspace
        views = list(workspace.view_order)
        record("已存在多个视图（新建切片页会自动开新视图）", len(views) >= 2, f"views={views}")
        if len(views) >= 2:
            active = workspace.active_view_id
            overlays = {v: window.view_surfaces(v).canvas_tool_overlay for v in views}

            def visible_matches(target):
                return all(overlays[v].isVisible() == (v == target) for v in views)

            record(
                "只有聚焦视图显示工具条",
                wait_until(lambda: visible_matches(active)),
                f"active={active}",
            )
            other = next(v for v in views if v != active)
            workspace.activate_view(other)
            wait_for(lambda: window._render_exact_ready, "切到另一个视图")
            record(
                "切换后工具条跟着换到新聚焦视图",
                wait_until(lambda: visible_matches(other)),
                f"active={workspace.active_view_id}",
            )
            record(
                "聚焦后工具条完全不透明",
                abs(overlays[other].windowOpacity() - 1.0) < 1e-6,
                f"opacity={overlays[other].windowOpacity()}",
            )
            save_desktop("desktop-multi-view.png")

        if args.hold:
            app.exec()
    except Exception as exc:
        record("验收步骤异常", False, f"{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        report = {
            "data": str(args.data),
            "platform": os.environ.get("QT_QPA_PLATFORM"),
            "device_pixel_ratio": window.devicePixelRatioF(),
            "qt_scale_factor": os.environ.get("QT_SCALE_FACTOR"),
            "results": results,
            "screenshots": sorted(screenshots),
            "pixel_source": "QWidget.grab()（Qt 渲染，不受桌面遮挡影响）",
            "automatic_screenshots_only": True,
            "not_executed": [
                "维护者人工视觉复核（圆角观感、灰边、拖动残影）",
                "维护者真实鼠标拖动手感与流畅度认可",
                "跨屏与多显示器 DPI 切换",
                "科研出图质量认可",
            ],
        }
        (args.output_dir / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        window.close()
        QApplication.processEvents()
    return 1 if any(not item["ok"] for item in results) else 0


if __name__ == "__main__":
    sys.exit(main())
