# -*- coding: utf-8 -*-
"""复现「把 3D 视图拖进右侧视图区域后是空白」，并记录每次渲染落到哪套渲染面上。

覆盖：拖入建视图、点选切换、关闭后复用旧画布、视图全关后再拖入、拖入没有视图的分组页。
每一步记录各视图渲染面的相机、帧缓冲内容与画面占比；渲染日志逐条记下体渲染落在哪套画布上。

画面证据以各视图的帧缓冲存图（``*_<view>.png``）为准：``window.grab()`` 抓不到原生 VTK 窗口，
``*_screen.png`` 是桌面抓图，BandScope 窗口不在最前面时会抓到别的应用。

输出：``.local/outputs/view-grid-blank/report.json`` 与若干截图。

用法: .venv/Scripts/python.exe scripts/diagnostics/probe_view_grid_blank.py [npz路径]
默认数据: .local/data/WSe2_step.npz
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

import numpy as np
from PyQt5.QtCore import QMimeData, QPoint, Qt, QTimer
from PyQt5.QtGui import QDropEvent, QImage, QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.ui import theme
from bandscope.ui.view_mime import PAGE_MIME

NPZ = None
OUT_DIR = None
state = {}
render_log = []
report = {"steps": []}


def log(message):
    print(message, flush=True)


def ws(window):
    return window.left_workspace


def grid(window):
    return window.left_workspace.view_grid


def drop_page(window, page_id):
    """注入投放事件：载荷与页面树拖拽一致。"""
    target = grid(window).rect().center()
    mime = QMimeData()
    mime.setData(PAGE_MIME, str(page_id).encode("utf-8"))
    event = QDropEvent(target, Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
    grid(window).dropEvent(event)
    return event


def click_view(window, view_id):
    body = grid(window)._bodies[view_id]
    pos = body.rect().center()
    for kind, button, buttons in (
        (QMouseEvent.MouseButtonPress, Qt.LeftButton, Qt.LeftButton),
        (QMouseEvent.MouseButtonRelease, Qt.LeftButton, Qt.NoButton),
    ):
        event = QMouseEvent(kind, pos, body.mapToGlobal(pos), button, buttons, Qt.NoModifier)
        QApplication.sendEvent(body, event)


def _image_stats(image):
    """返回 (主色占比, 与主色不同的像素占比, 标准差)。"""
    array = np.frombuffer(image.bits().asstring(image.byteCount()), dtype=np.uint8)
    array = array.reshape(image.height(), image.width(), 4)[..., :3]
    flat = array.reshape(-1, 3)
    colors, counts = np.unique(flat, axis=0, return_counts=True)
    dominant = counts.max() / flat.shape[0]
    if flat.shape[0]:
        distance = np.abs(flat.astype(np.int16) - colors[counts.argmax()].astype(np.int16)).sum(axis=1)
        diff = float((distance > 24).mean())
    else:
        diff = 0.0
    return round(float(dominant), 4), round(diff, 4), round(float(flat.std()), 3)


def cell_stats(window, view_id):
    rect = grid(window).body_rect(view_id)
    if rect.isEmpty():
        return None
    top_left = grid(window).mapTo(window, rect.topLeft())
    pixmap = window.grab()
    ratio = float(pixmap.devicePixelRatioF())
    image = pixmap.toImage().copy(
        int(round(top_left.x() * ratio)),
        int(round(top_left.y() * ratio)),
        int(round(rect.width() * ratio)),
        int(round(rect.height() * ratio)),
    )
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return None
    return dict(zip(("dominant", "different", "std"), _image_stats(image)))


def plotter_stats(surfaces):
    try:
        image = surfaces.plotter.screenshot(return_img=True)
    except Exception as exc:  # 画布没显示过 / 渲染窗口忙
        return {"error": f"{type(exc).__name__}: {exc}"}
    if image is None:
        return {"error": "screenshot 返回 None"}
    array = np.asarray(image)
    if array.ndim != 3:
        return {"error": f"形状异常 {array.shape}"}
    flat = array.reshape(-1, array.shape[-1])
    colors, counts = np.unique(flat, axis=0, return_counts=True)
    background = colors[counts.argmax()].astype(np.int16)
    distance = np.abs(flat.astype(np.int16) - background).sum(axis=1)
    return {
        "shape": list(array.shape),
        "distinct_colors": int(colors.shape[0]),
        "dominant": round(float(counts.max() / flat.shape[0]), 4),
        # 与主色（画布底色）不同的像素占比：只有色条和方向标时约 3%，有数据体时约 25%。
        "different": round(float((distance > 24).mean()), 4),
        "std": round(float(flat.std()), 3),
    }


def dump(window, label, *, with_pixels=True):
    workspace = ws(window)
    panel = grid(window)
    registry = window.__dict__.get("_view_surfaces", {})
    pool = window.__dict__.get("_surface_pool", [])
    entry = {
        "label": label,
        "t": round(time.monotonic() - state["t0"], 2),
        "active_view_id": workspace.active_view_id,
        "current_page_id": workspace.current_page_id,
        "active_plotter_id": id(window.plotter),
        "active_stack_id": id(window.left_display_stack),
        "render_exact_ready": bool(window.__dict__.get("_render_exact_ready")),
        "context_view": (window.current_render_context or {}).get("view")
        if isinstance(window.current_render_context, dict)
        else None,
        "grid_has_surfaces": panel.has_surfaces(),
        "grid_surface_ids": sorted(panel._surfaces),
        "parked": len(panel._parked),
        "pool": len(pool),
        "registry_ids": sorted(str(key) for key in registry),
        "views": [],
    }
    for view_id in workspace.view_order:
        record = workspace.views[view_id]
        spec = workspace.page_specs.get(record.page_id)
        surfaces = registry.get(view_id)
        widget = panel._surfaces.get(view_id)
        item = {
            "view_id": view_id[:8],
            "page": getattr(spec, "title", "?"),
            "page_kind": getattr(spec, "page_kind", "?"),
            "active": view_id == workspace.active_view_id,
            "in_grid": widget is not None,
            "in_registry": surfaces is not None,
            "snapshot": record.snapshot is not None,
        }
        if widget is not None:
            item["grid_geometry"] = [widget.x(), widget.y(), widget.width(), widget.height()]
            item["grid_visible"] = widget.isVisible()
            item["grid_parent_is_grid"] = widget.parentWidget() is panel
        if surfaces is not None:
            item["stack_id"] = id(surfaces.stack)
            item["plotter_id"] = id(surfaces.plotter)
            item["stack_index"] = surfaces.stack.currentIndex()
            item["interactive"] = not surfaces.stack.testAttribute(Qt.WA_TransparentForMouseEvents)
            try:
                item["actors"] = len(surfaces.plotter.renderer.actors)
                item["camera"] = [
                    [round(float(v), 3) for v in vector]
                    for vector in surfaces.plotter.camera_position
                ]
            except Exception as exc:
                item["actors"] = f"{type(exc).__name__}: {exc}"
            if with_pixels:
                if surfaces.stack.currentIndex() == 0:
                    save_plotter_png(surfaces, f"{label}_{str(view_id)[:8]}.png")
                    item["plotter"] = plotter_stats(surfaces)
                    item["content"] = bool(
                        isinstance(item["plotter"], dict)
                        and item["plotter"].get("different", 0.0) > 0.10
                    )
                else:
                    image = surfaces.canvas_2d.grab().toImage()
                    item["canvas"] = dict(zip(("dominant", "different", "std"), _image_stats(image)))
                    item["content"] = bool(item["canvas"]["different"] > 0.01)
        if with_pixels:
            item["cell"] = cell_stats(window, view_id)
        entry["views"].append(item)
    report["steps"].append(entry)
    log(f"--- {label} (t={entry['t']}s) active={str(entry['active_view_id'])[:8]} "
        f"plotter={entry['active_plotter_id']} grid_surfaces={len(panel._surfaces)} "
        f"registry={len(registry)} pool={len(pool)}")
    for item in entry["views"]:
        log(f"    view {item['view_id']} page={item['page']}({item['page_kind']}) active={item['active']} "
            f"grid={item['in_grid']} reg={item['in_registry']} plotter={item.get('plotter_id')} idx={item.get('stack_index')} "
            f"actors={item.get('actors')} content={item.get('content')} cell={item.get('cell')}")
    return entry


def save_shot(window, name):
    path = os.path.join(OUT_DIR, name)
    window.grab().save(path)
    log(f"[SHOT] {path}")
    # 控件抓图抓不到原生 VTK 窗口：再存一张屏幕抓取，反映用户实际看到的画面。
    screen = QApplication.primaryScreen()
    if screen is not None:
        geometry = window.frameGeometry()
        screen_path = os.path.join(OUT_DIR, name.replace(".png", "_screen.png"))
        screen.grabWindow(
            0, geometry.x(), geometry.y(), geometry.width(), geometry.height()
        ).save(screen_path)
        log(f"[SCREEN] {screen_path}")


def save_plotter_png(surfaces, name):
    """把三维画布的帧缓冲存成 PNG（VTK 实际画出来的内容）。"""
    try:
        array = np.ascontiguousarray(np.asarray(surfaces.plotter.screenshot(return_img=True)))
    except Exception as exc:
        log(f"[PLOTTER] {name} 失败：{type(exc).__name__}: {exc}")
        return
    if array.ndim != 3 or array.shape[0] <= 0 or array.shape[1] <= 0:
        return
    height, width, channels = array.shape
    if channels == 4:
        image = QImage(array.data, width, height, 4 * width, QImage.Format_RGBA8888)
    elif channels == 3:
        image = QImage(array.data, width, height, 3 * width, QImage.Format_RGB888)
    else:
        return
    path = os.path.join(OUT_DIR, name)
    image.copy().save(path)
    log(f"[PLOTTER] {path}")


def main():
    global NPZ, OUT_DIR
    from scripts.validation._common import REPO_ROOT, arguments

    args = arguments(
        "view-grid-blank",
        dynamic=True,
        default_data=REPO_ROOT / ".local" / "data" / "WSe2_step.npz",
    )
    NPZ, OUT_DIR = str(args.data), str(args.output_dir)
    state["t0"] = time.monotonic()

    app = QApplication(sys.argv)

    import bandscope.app.refactored_app as refactored_app
    from bandscope.rendering.render_core import VolumeRenderSession

    class _NullUpdateController:
        def __init__(self, *args, **kwargs):
            pass

        def check_automatically(self):
            pass

        def shutdown(self, **kwargs):
            pass

    class _NullToast:
        def __init__(self, *args, **kwargs):
            pass

        def show(self, *args, **kwargs):
            pass

        def clear(self):
            pass

    refactored_app.UpdateController = _NullUpdateController
    refactored_app.ToastManager = _NullToast

    # 记录每次体渲染落到哪一套渲染面（session / plotter / 当时的活动 plotter）。
    original_render = VolumeRenderSession.render

    def traced_render(self, *args, **kwargs):
        render_log.append(
            {
                "t": round(time.monotonic() - state["t0"], 3),
                "session_id": id(self),
                "plotter_id": id(getattr(self, "plotter", None)),
                "active_plotter_id": id(window.plotter),
                "page_id": str(ws(window).current_page_id)[:8],
                "view_id": str(ws(window).active_view_id)[:8],
                "quality": kwargs.get("quality"),
            }
        )
        return original_render(self, *args, **kwargs)

    VolumeRenderSession.render = traced_render

    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *_args: None
    window._show_message = lambda title, text, icon=None: log(f"[MSG] {title}: {text}")
    window.show()
    window.resize(1500, 950)
    VolumeRenderSession.render = traced_render

    def finish():
        save_shot(window, "final.png")
        report["render_log"] = render_log
        report["data"] = NPZ
        path = os.path.join(OUT_DIR, "report.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(report, handle, ensure_ascii=False, indent=2)
        log(f"[REPORT] {path}")
        log(
            "[GROUP] previous_view=%s new_view=%s page=%s"
            % (
                str(state.get("group_previous_view"))[:8],
                str(state.get("group_new_view"))[:8],
                str(state.get("group_copy"))[:8],
            )
        )
        log(f"[RENDERS] {len(render_log)}")
        for item in render_log:
            log(f"    t={item['t']} session={item['session_id']} plotter={item['plotter_id']} "
                f"active_plotter={item['active_plotter_id']} page={item['page_id']} view={item['view_id']} q={item['quality']}")
        window.close()
        app.exit(0)

    def guarded(step):
        def run():
            try:
                step()
            except Exception as exc:
                import traceback

                traceback.print_exc()
                report["error"] = f"{step.__name__}: {exc!r}"
                finish()

        return run

    def step_loaded():
        workspace = ws(window)
        state["home"] = workspace.home_page_id
        dump(window, "loaded")
        # 造第二个 3D 页面：把主页复制到分组里。
        group = workspace.create_group("诊断分组")
        copied = workspace.copy_page_to_group(state["home"], group.group_id)
        state["copy"] = copied.page_id
        # 复制会激活新页：活动视图被重绑到副本上，主页视图就没有了。
        dump(window, "after_copy")
        QTimer.singleShot(2500, guarded(step_drop))

    def step_drop():
        workspace = ws(window)
        # 确保主页有一个视图（复制后活动视图被重绑到副本）。
        if workspace.view_for_page(state["home"]) is None:
            drop_page(window, state["home"])
            log("[INFO] 先把主页拖回一个视图")
            QTimer.singleShot(2500, guarded(step_drop_copy))
            return
        QTimer.singleShot(0, guarded(step_drop_copy))

    def step_drop_copy():
        before = len(ws(window).view_order)
        drop_page(window, state["copy"])
        state["dropped_view"] = ws(window).active_view_id
        dump(window, "right_after_drop", with_pixels=False)
        log(f"[INFO] 视图数 {before} -> {len(ws(window).view_order)}")
        QTimer.singleShot(4000, guarded(step_drop_settled))

    def step_drop_settled():
        dump(window, "drop_settled")
        save_shot(window, "01_after_drop.png")
        QTimer.singleShot(300, guarded(step_click_other))

    def step_click_other():
        workspace = ws(window)
        other = next(
            view_id for view_id in workspace.view_order if view_id != workspace.active_view_id
        )
        state["other"] = other
        click_view(window, other)
        dump(window, "right_after_click", with_pixels=False)
        QTimer.singleShot(3000, guarded(step_click_settled))

    def step_click_settled():
        dump(window, "click_settled")
        save_shot(window, "02_after_click.png")
        QTimer.singleShot(300, guarded(step_close_reopen))

    def step_close_reopen():
        workspace = ws(window)
        closing = workspace.active_view_id
        grid(window)._headers[closing].close_button.click()
        QApplication.processEvents()
        dump(window, "after_close", with_pixels=False)
        for page_id in (state["home"], state["copy"]):
            if workspace.view_for_page(page_id) is None:
                drop_page(window, page_id)
        dump(window, "right_after_reopen", with_pixels=False)
        QTimer.singleShot(4000, guarded(step_reopen_settled))

    def step_reopen_settled():
        dump(window, "reopen_settled")
        save_shot(window, "03_after_reopen.png")
        QTimer.singleShot(300, guarded(step_empty_state))

    def step_empty_state():
        workspace = ws(window)
        state["current_before"] = workspace.current_page_id
        for view_id in list(workspace.view_order):
            workspace.close_view(view_id)
        QApplication.processEvents()
        dump(window, "after_close_all", with_pixels=False)
        drop_page(window, state["current_before"])
        dump(window, "right_after_empty_drop", with_pixels=False)
        QTimer.singleShot(4000, guarded(step_empty_settled))

    def step_empty_settled():
        dump(window, "empty_drop_settled")
        save_shot(window, "04_after_empty_drop.png")
        QTimer.singleShot(300, guarded(step_camera_probe))

    def step_camera_probe():
        """记录每套渲染面的相机与体数据包围盒；再试着重新取景，看数据体是否出现。"""
        registry = window.__dict__.get("_view_surfaces", {})
        probe = []
        for view_id, surfaces in registry.items():
            plotter = surfaces.plotter
            actors = []
            for name, actor in plotter.renderer.actors.items():
                try:
                    actors.append(
                        {
                            "name": str(name),
                            "type": type(actor).__name__,
                            "visible": bool(actor.GetVisibility()),
                            "bounds": [round(float(value), 3) for value in actor.GetBounds()],
                        }
                    )
                except Exception as exc:
                    actors.append({"name": str(name), "error": f"{type(exc).__name__}: {exc}"})
            entry = {
                "view_id": str(view_id)[:8],
                "camera": [[round(float(v), 3) for v in vector] for vector in plotter.camera_position],
                "view_angle": round(float(plotter.camera.view_angle), 3),
                "actors": actors,
                "pending_volume_intro": bool(window.__dict__.get("_pending_volume_intro")),
                "pending_volume_transition": bool(window.__dict__.get("_pending_volume_transition")),
            }
            probe.append(entry)
            log(f"[PROBE] view {entry['view_id']} camera={entry['camera']} angle={entry['view_angle']}")
            for actor in actors:
                log(f"        actor {actor}")
        report["camera_probe"] = probe
        QTimer.singleShot(500, guarded(step_group_drop))

    def step_group_drop():
        """造一个没有视图的分组页：先复制主页，再把活动视图重绑到别的页面。"""
        workspace = ws(window)
        group = workspace.create_group("诊断分组二")
        copied = workspace.copy_page_to_group(state["home"], group.group_id)
        state["group_copy"] = copied.page_id
        workspace.activate_page(state["copy"])
        QApplication.processEvents()
        state["group_previous_view"] = workspace.active_view_id
        dump(window, "group_before_drop", with_pixels=False)
        QTimer.singleShot(2500, guarded(step_group_drop_do))

    def step_group_drop_do():
        workspace = ws(window)
        state["group_previous_view"] = workspace.active_view_id
        drop_page(window, state["group_copy"])
        state["group_new_view"] = workspace.active_view_id
        dump(window, "right_after_group_drop", with_pixels=False)
        QTimer.singleShot(4000, guarded(step_group_drop_settled))

    def step_group_drop_settled():
        dump(window, "group_drop_settled")
        save_shot(window, "05_after_group_drop.png")
        QTimer.singleShot(300, guarded(finish))

    window.load_data(NPZ)
    QTimer.singleShot(8000, guarded(step_loaded))
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
