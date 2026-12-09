"""2D 切片页左上角数据体小图与切片范围标记的真实窗口验收。

用法：.venv/Scripts/python.exe scripts/validation/verify_slice_locator.py [data.npz]
默认读取 .local/data/WSe2_step.npz，输出 .local/outputs/slice-locator/。
需要桌面环境与 OpenGL；自动化回归不依赖本脚本。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "windows" if sys.platform == "win32" else "xcb")
_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-slice-locator-")
os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(Path(_SANDBOX.name) / "extensions")

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QEvent, QPoint, QPointF, QSettings, Qt
from PyQt5.QtGui import QMouseEvent, QWheelEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication

QSettings.setDefaultFormat(QSettings.IniFormat)
for _scope in (QSettings.UserScope, QSettings.SystemScope):
    QSettings.setPath(QSettings.IniFormat, _scope, _SANDBOX.name)

import numpy as np

from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality


class _NullUpdateController:
    def __init__(self, *args, **kwargs):
        pass

    def check_automatically(self):
        pass

    def shutdown(self, **kwargs):
        pass


def wait_for(predicate, description, timeout=90):
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        QApplication.processEvents()
        if predicate():
            return
        QTest.qWait(200)
    raise AssertionError(f"等待{description}超时")


def send_mouse(widget, event_type, position, button, buttons, modifiers=Qt.NoModifier):
    QApplication.sendEvent(
        widget, QMouseEvent(event_type, QPointF(position), button, buttons, modifiers)
    )
    QApplication.processEvents()


def drag(widget, start, target, *, modifiers=Qt.NoModifier):
    send_mouse(widget, QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton, modifiers)
    middle = QPoint(
        int((start.x() + target.x()) / 2), int((start.y() + target.y()) / 2)
    )
    send_mouse(widget, QEvent.MouseMove, middle, Qt.NoButton, Qt.LeftButton, modifiers)
    send_mouse(widget, QEvent.MouseMove, target, Qt.NoButton, Qt.LeftButton, modifiers)
    send_mouse(widget, QEvent.MouseButtonRelease, target, Qt.LeftButton, Qt.NoButton, modifiers)


def drag_steps(widget, start, step, count, *, modifiers=Qt.NoModifier):
    """按固定步长连续拖动；越极点这类连续性验收需要小步长。"""

    send_mouse(widget, QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton, modifiers)
    position = QPointF(start)
    for _ in range(count):
        position = QPointF(position.x() + step[0], position.y() + step[1])
        send_mouse(widget, QEvent.MouseMove, position, Qt.NoButton, Qt.LeftButton, modifiers)
    send_mouse(widget, QEvent.MouseButtonRelease, position, Qt.LeftButton, Qt.NoButton, modifiers)


def click(widget, position):
    send_mouse(widget, QEvent.MouseButtonPress, position, Qt.LeftButton, Qt.LeftButton)
    send_mouse(widget, QEvent.MouseButtonRelease, position, Qt.LeftButton, Qt.NoButton)


def collapse_point(locator):
    rect = locator._collapse_button_rect()
    return QPoint(int(rect.center().x()), int(rect.center().y()))


def expand_point(locator):
    return QPoint(locator.width() // 2, locator.height() // 2)


def send_wheel(widget, delta):
    position = QPointF(74, 74)
    QApplication.sendEvent(widget, QWheelEvent(
        position, position, QPoint(0, 0), QPoint(0, int(delta)),
        Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase, False,
    ))
    QApplication.processEvents()


def image_stats(image):
    """QImage 的像素统计：非透明像素占比与亮度标准差。"""

    if image is None or image.isNull():
        return None
    width, height = image.width(), image.height()
    buffer = np.frombuffer(image.bits().asstring(width * height * 4), dtype=np.uint8)
    pixels = buffer.reshape(height, width, 4)
    visible = pixels[:, :, 3] > 0
    if not np.any(visible):
        return {"visible_fraction": 0.0, "luma_std": 0.0}
    luma = pixels[:, :, :3].astype(np.float64).mean(axis=2)
    return {
        "visible_fraction": float(np.mean(visible)),
        "luma_std": float(np.std(luma[visible])),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", nargs="?", type=Path, default=REPO_ROOT / ".local/data/WSe2_step.npz")
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / ".local/outputs/slice-locator")
    parser.add_argument("--hold", action="store_true")
    args = parser.parse_args()
    if not args.data.is_file():
        parser.error(f"数据文件不存在：{args.data}")
    args.output_dir.mkdir(parents=True, exist_ok=True)

    import bandscope.app.refactored_app as refactored_app
    from bandscope.rendering import slice_locator
    from bandscope.ui import theme
    from bandscope.ui.result_workspace import AnalysisPageSpec

    refactored_app.UpdateController = _NullUpdateController
    app = QApplication.instance() or QApplication(sys.argv)
    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *_args: None
    window.showNormal()
    window.resize(1500, 920)
    window.show()
    QApplication.processEvents()

    results = []
    report = {
        "data": str(args.data),
        "output_dir": str(args.output_dir),
        "executed": {},
        "device_pixel_ratio": None,
        "manual_visual_review": "未执行：自动截图不代表人工视觉复核",
    }

    def record(name, ok, detail=""):
        results.append({"item": name, "ok": bool(ok), "detail": str(detail)})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}  {detail}", flush=True)

    def capture(name, settle_ms=400):
        QApplication.processEvents()
        if settle_ms:
            QTest.qWait(settle_ms)
        path = args.output_dir / f"{name}.png"
        window.grab().save(str(path))
        return path

    # ------------------------------------------------------------------
    # 加载数据
    # ------------------------------------------------------------------
    assert window.load_data(str(args.data)), "数据加载失败"
    wait_for(lambda: window.core.raw_data is not None, "数据加载")
    wait_for(lambda: window._camera_view_active(), "3D 场景就绪")
    home = window.left_workspace.current_spec()
    locator = window.slice_locator
    report["device_pixel_ratio"] = float(window.canvas_2d.devicePixelRatioF())
    capture("01-home-3d")

    def settle_locator():
        wait_for(
            lambda: locator.scene_ready and locator._interval is window.axis_interval,
            "定位器绑定到当前页区间",
        )
        wait_for(
            lambda: (window.__dict__.get("_slice_locator_cache") or {}).get("image") is not None
            or locator._image is not None,
            "小图渲染",
            timeout=60,
        )

    def projection_matches_camera():
        """小图投影是否已按当前相机重算（拖拽有节流、滚轮落定有防抖）。"""

        camera = window._locator_camera(locator._frame)
        expected = slice_locator.parallel_projection(camera, locator._projection.size)
        points = locator._frame.box_corners()
        return bool(np.allclose(
            expected.project(points), locator._projection.project(points), atol=0.5
        ))

    def slab_inside_image(axis, low, up):
        frame = locator._frame
        origin = float(frame.origin_index[axis])
        extent = float(frame.extent_index[axis])
        low = min(max(float(low), origin), extent)
        up = min(max(float(up), origin), extent)
        corners = locator._to_widget(
            locator._projection.project(frame.slab_corners(axis, low, up))
        )
        return bool(np.all(corners >= locator.PADDING - 0.5)) and bool(
            np.all(corners <= locator.PADDING + locator.IMAGE_SIZE + 0.5)
        )

    def check_page(name, expected_axis):
        spec = window.left_workspace.current_spec()
        ok = locator.scene_ready and locator.axis == expected_axis
        low, up = locator._slab_range()
        if spec.page_kind == "home":
            info = spec.params.get("home_slice_info") or {}
            expected = tuple(info.get("range") or (info.get("index"), info.get("index")))
        else:
            expected = (int(spec.params["low"]), int(spec.params["up"]))
        expected = tuple(sorted(int(value) for value in expected))
        ok = ok and (int(low), int(up)) == expected
        record(f"{name}：定位器可见且标记范围与页面一致", ok,
               f"axis={locator.axis} slab=({low:.4g}, {up:.4g})")

        cache = window.__dict__.get("_slice_locator_cache") or {}
        stats = image_stats(locator._image)
        record(
            f"{name}：迷你体渲染非空",
            bool(stats and stats["visible_fraction"] > 0.02 and stats["luma_std"] > 1.0),
            json.dumps(stats, ensure_ascii=False) if stats else "无图像",
        )
        record(
            f"{name}：投影残差在容差内",
            float(cache.get("residual", 99.0)) <= 1.5,
            f"residual={cache.get('residual')}",
        )
        record(f"{name}：标记落在小图范围内", slab_inside_image(expected_axis, low, up))
        record(
            f"{name}：面板没有读数行",
            locator.height() == locator.IMAGE_SIZE + 2 * locator.PADDING,
            f"height={locator.height()}",
        )

        axes_bbox = window.ax_2d.get_window_extent()
        title_bbox = window.ax_2d.title.get_window_extent()
        canvas_height = window.canvas_2d.height()
        rect = locator.geometry()

        def to_canvas(bbox):
            return (
                float(bbox.x0), float(canvas_height - bbox.y1),
                float(bbox.x1), float(canvas_height - bbox.y0),
            )

        def overlap(a, b):
            x0 = max(a[0], b[0])
            y0 = max(a[1], b[1])
            x1 = min(a[2], b[2])
            y1 = min(a[3], b[3])
            return max(0.0, x1 - x0) * max(0.0, y1 - y0)

        locator_box = (
            float(rect.left()), float(rect.top()), float(rect.right()), float(rect.bottom())
        )
        report.setdefault("occupancy", {})[name] = {
            "locator_rect": locator_box,
            "axes_rect": to_canvas(axes_bbox),
            "title_rect": to_canvas(title_bbox),
            "overlap_axes_px2": overlap(locator_box, to_canvas(axes_bbox)),
            "overlap_title_px2": overlap(locator_box, to_canvas(title_bbox)),
        }
        return spec

    # ------------------------------------------------------------------
    # XY / XZ / YZ 切片
    # ------------------------------------------------------------------
    slices = {}
    for plane, axis, label in (("xy", 2, "XY"), ("xz", 1, "XZ"), ("yz", 0, "YZ")):
        window.left_workspace.activate_page(home.page_id)
        wait_for(lambda: window._camera_view_active(), "回到 3D 场景")
        window.on_canvas_axis_slice(plane)
        wait_for(
            lambda: window.left_workspace.current_spec() is not None
            and window.left_workspace.current_spec().page_kind == "axis_integral",
            f"{label} 切片建页",
        )
        # 新结果页会开在新视图里并切过去：定位器跟着活动视图走。
        locator = window.slice_locator
        settle_locator()
        slices[label] = check_page(f"{label} 切片", axis)
        capture(f"02-{label.lower()}-slice")

    # ------------------------------------------------------------------
    # 拖动只旋转观察方向：区间与页面参数不变，小图重渲染
    # ------------------------------------------------------------------
    window.left_workspace.activate_page(slices["XY"].page_id)
    wait_for(lambda: window.left_workspace.current_spec() is slices["XY"], "回到 XY 切片页")
    locator = window.slice_locator
    settle_locator()
    spec = window.left_workspace.current_spec()
    interval = window.axis_interval
    before_interval = (float(interval.low), float(interval.up), float(interval.center))
    before_indices = (int(spec.params["low"]), int(spec.params["up"]))
    before_angles = (locator.azimuth, locator.elevation)
    before_key = (window.__dict__.get("_slice_locator_cache") or {}).get("key")
    drag(locator, QPoint(60, 60), QPoint(130, 95))
    wait_for(lambda: (locator.azimuth, locator.elevation) != before_angles, "拖动旋转生效")
    wait_for(
        lambda: (window.__dict__.get("_slice_locator_cache") or {}).get("key") != before_key,
        "旋转后小图重渲染",
    )
    record(
        "拖动旋转小图观察方向",
        (locator.azimuth, locator.elevation) != before_angles,
        f"azimuth {before_angles[0]:.2f} -> {locator.azimuth:.2f}，"
        f"elevation {before_angles[1]:.2f} -> {locator.elevation:.2f}",
    )
    record(
        "拖动不改变切片范围与页面参数",
        (float(interval.low), float(interval.up), float(interval.center)) == before_interval
        and (int(spec.params["low"]), int(spec.params["up"])) == before_indices,
    )
    record("旋转后小图已重渲染", True)
    capture("03-xy-after-rotation")

    # ------------------------------------------------------------------
    # 翻面：竖直连续拖过半圈，相机落到正对面且画面不突然翻面
    # ------------------------------------------------------------------
    before_direction = locator.direction
    before_key = (window.__dict__.get("_slice_locator_cache") or {}).get("key")
    drag_steps(locator, QPoint(74, 20), (0, 2), 67)
    wait_for(lambda: float(locator.direction @ before_direction) < -0.99, "翻到对侧")
    wait_for(
        lambda: (window.__dict__.get("_slice_locator_cache") or {}).get("key") != before_key,
        "翻面后小图重渲染",
    )
    record(
        "竖直拖过半圈可以翻面",
        float(locator.direction @ before_direction) < -0.99,
        f"与起始方向点积 {float(locator.direction @ before_direction):.4f}",
    )
    capture("03b-xy-flipped-over-the-pole")

    # ------------------------------------------------------------------
    # Ctrl+左键滚转：观察方向不动，只转画面
    # ------------------------------------------------------------------
    before_direction = locator.direction
    before_roll = locator.roll
    drag(locator, QPoint(120, 40), QPoint(60, 110), modifiers=Qt.ControlModifier)
    wait_for(lambda: abs(locator.roll - before_roll) > 1.0, "滚转生效")
    record(
        "Ctrl+左键只滚转、不改变观察方向",
        bool(np.allclose(locator.direction, before_direction, atol=1e-9))
        and abs(locator.roll - before_roll) > 1.0,
        f"roll {before_roll:.2f} -> {locator.roll:.2f}",
    )
    capture("03c-xy-rolled")

    # ------------------------------------------------------------------
    # 滚轮推拉距离；中键不平移
    # ------------------------------------------------------------------
    frame = locator._frame
    plain_camera = window._locator_camera(frame)
    send_wheel(locator, 120)
    send_wheel(locator, 120)
    wait_for(lambda: locator.zoom > 1.4, "滚轮放大")
    closer_camera = window._locator_camera(frame)
    record(
        "滚轮前推两格放大到约 1.21 倍的平方",
        abs(locator.zoom - 1.21 ** 2) < 1e-9
        and abs(
            plain_camera["parallel_scale"] / closer_camera["parallel_scale"] - locator.zoom
        ) < 1e-9,
        f"zoom={locator.zoom:.4f}",
    )
    capture("03d-xy-wheel-zoomed-in")
    send_wheel(locator, -120)
    send_wheel(locator, -120)
    wait_for(lambda: abs(locator.zoom - 1.0) < 1e-9, "滚轮还原")
    wait_for(projection_matches_camera, "滚轮还原后小图重渲染")

    before_state = (locator.direction, locator.view_up, locator.zoom)
    send_mouse(locator, QEvent.MouseButtonPress, QPoint(60, 60), Qt.MiddleButton, Qt.MiddleButton)
    send_mouse(locator, QEvent.MouseMove, QPoint(120, 100), Qt.NoButton, Qt.MiddleButton)
    send_mouse(locator, QEvent.MouseButtonRelease, QPoint(120, 100), Qt.MiddleButton, Qt.NoButton)
    record(
        "中键拖动不平移",
        bool(np.allclose(locator.direction, before_state[0]))
        and bool(np.allclose(locator.view_up, before_state[1]))
        and locator.zoom == before_state[2],
    )

    # ------------------------------------------------------------------
    # 折叠图标：收起后只剩左上角的展开按钮；收起期间宿主不取数不渲染
    # ------------------------------------------------------------------
    click(locator, collapse_point(locator))
    wait_for(lambda: locator.collapsed, "折叠生效")
    record(
        "点击右下角图标收起缩略图",
        locator.collapsed
        and locator.width() == locator.EXPAND_BUTTON_SIZE
        and locator.height() == locator.EXPAND_BUTTON_SIZE
        and not locator.isHidden(),
        f"size={locator.width()}x{locator.height()}",
    )
    capture("03e-collapsed")

    window._slice_locator_cache = None
    window._slice_locator_volume_cache = None
    window._sync_slice_locator(spec, window.current_render_context)
    record(
        "收起期间宿主不取数、不渲染",
        locator.collapsed
        and window.__dict__.get("_slice_locator_cache") is None
        and window.__dict__.get("_slice_locator_volume_cache") is None,
    )

    click(locator, expand_point(locator))
    wait_for(lambda: not locator.collapsed and locator.scene_ready, "展开生效")
    wait_for(projection_matches_camera, "展开后小图重渲染")
    wait_for(
        lambda: (window.__dict__.get("_slice_locator_cache") or {}).get("image") is not None,
        "展开后小图渲染",
        timeout=60,
    )
    record(
        "点击左上角按钮展开并补渲染",
        not locator.collapsed
        and locator.width() == locator.IMAGE_SIZE + 2 * locator.PADDING
        and (window.__dict__.get("_slice_locator_cache") or {}).get("image") is not None,
    )
    capture("03f-expanded-again")

    # ------------------------------------------------------------------
    # 标记跟随底部区间条
    # ------------------------------------------------------------------
    before_slab = locator._slab_range()
    interval.set_low(float(interval.minimum))
    window.axis_interval_controller.sync_widgets()
    window._refresh_slice_locator_marker()
    after_slab = locator._slab_range()
    record(
        "标记跟随区间变化",
        before_slab != after_slab,
        f"slab {before_slab} -> {after_slab}",
    )

    # ------------------------------------------------------------------
    # 图像翻转对小图生效
    # ------------------------------------------------------------------
    frame = locator._frame
    wait_for(projection_matches_camera, "翻转前小图与当前相机一致")
    plain_axis = locator._projection.project(np.stack(frame.axis_endpoints(2)))
    window.timeline_bar.switch_flip.setChecked(True)
    wait_for(lambda: window._locator_flip_desired(), "翻转开关生效")
    window._resync_slice_locator()
    flipped_axis = locator._projection.project(np.stack(frame.axis_endpoints(2)))
    plain_delta = plain_axis[1] - plain_axis[0]
    flipped_delta = flipped_axis[1] - flipped_axis[0]
    # 相机绕到对侧并把 up 取反 = 画面上下镜像：横向不变、纵向反向（任意滚转角下都成立）。
    mirrored = bool(np.allclose(
        flipped_delta * np.array([1.0, -1.0]), plain_delta, atol=1.0
    ))
    record(
        "图像翻转让小图 E 轴在屏幕上纵向反向", mirrored,
        f"delta {np.round(plain_delta, 2)} -> {np.round(flipped_delta, 2)}",
    )
    capture("04-xy-e-flipped")
    window.timeline_bar.switch_flip.setChecked(False)
    wait_for(lambda: not window._locator_flip_desired(), "翻转开关复位")
    window._resync_slice_locator()

    # ------------------------------------------------------------------
    # 单层切片页：零厚度标记
    # ------------------------------------------------------------------
    # 收起状态不跨页：先在当前页收起，再换到单层切片页，应当自动展开。
    click(locator, collapse_point(locator))
    wait_for(lambda: locator.collapsed, "换页前收起")
    params = dict(home.params)
    single = AnalysisPageSpec(
        window._make_page_id(), "单层切片（验收）", "home", "system",
        params=params, source_page_id=home.page_id, source_title=home.title,
        data_scope_id=home.data_scope_id,
    )
    window._seed_control_state_for_spec(single)
    window._seed_axis_interval_params(single, axis_index=2, low=4, up=4, mid=4, locked=True)
    single.params["home_slice_info"] = {
        "axis": 2, "index": 4, "mode": "integral", "range": (4, 4),
    }
    window.left_workspace.add_page(single)
    locator = window.slice_locator
    settle_locator()
    report["executed"]["crop_click_path"] = False
    low, up = locator._slab_range()
    record("单层切片页标记为零厚度", locator.scene_ready and abs(low - up) < 1e-9)
    record(
        "收起状态不跨页：换页后自动展开",
        not locator.collapsed and locator.scene_ready
        and locator.width() == locator.IMAGE_SIZE + 2 * locator.PADDING,
    )
    capture("05-single-layer")

    # ------------------------------------------------------------------
    # 主题、窄窗口、专注画布
    # ------------------------------------------------------------------
    theme.set_theme("dark")
    QTest.qWait(300)
    capture("06-dark-theme")
    click(locator, collapse_point(locator))
    wait_for(lambda: locator.collapsed, "深色主题下折叠")
    capture("06b-dark-collapsed")
    click(locator, expand_point(locator))
    wait_for(lambda: not locator.collapsed and locator.scene_ready, "深色主题下展开")
    theme.set_theme("light")
    QTest.qWait(300)
    capture("07-light-theme")
    window.resize(1100, 720)
    QTest.qWait(300)
    capture("08-narrow-window")
    # 专注画布：不再隐藏分析与页面侧栏；单一视图下整颗收起，多视图下放大当前视图。
    ws = window.left_workspace
    panel = ws.view_grid
    overlay = window.canvas_tool_overlay
    if len(ws.view_order) < 2:
        record(
            "单一视图下专注画布收起且侧栏保持可见",
            overlay.focus_button.isHidden()
            and window.right_panel.isVisible()
            and ws.page_tree.isVisible(),
        )
        window._set_canvas_focus_mode(True)
        QTest.qWait(300)
        record("单一视图下不会进入放大", not panel.is_zoomed())
        capture("09-focus-canvas")
        window._set_canvas_focus_mode(False)
    else:
        record(
            "多视图下专注画布可见且侧栏保持可见",
            not overlay.focus_button.isHidden()
            and window.right_panel.isVisible()
            and ws.page_tree.isVisible(),
        )
        window._set_canvas_focus_mode(True)
        QTest.qWait(300)
        record(
            "多视图下放大只摆活动视图",
            panel.is_zoomed() and panel.visible_view_ids() == [ws.active_view_id],
        )
        record(
            "放大不隐藏分析与页面侧栏",
            window.right_panel.isVisible() and ws.page_tree.isVisible(),
        )
        capture("09-focus-canvas")
        window._set_canvas_focus_mode(False)
        QTest.qWait(300)
        record(
            "再点一次回到多视图",
            not panel.is_zoomed() and panel.visible_view_ids() == list(ws.view_order),
        )
    window.resize(1500, 920)
    QTest.qWait(300)

    # ------------------------------------------------------------------
    # 出版导出不含定位器
    # ------------------------------------------------------------------
    try:
        from bandscope.exporting.publication_export import capture_snapshot, committed_style_for
        from bandscope.exporting.publication_models import OutputOptions
        from bandscope.exporting.publication_renderers import render_2d

        snapshot = capture_snapshot(window)
        style, _ = committed_style_for(window.settings, "2d")
        figure = render_2d(snapshot, style, {}, OutputOptions(), 150)
        figure.savefig(str(args.output_dir / "10-publication-2d.png"))
        record("出版导出图不含定位器（独立 Figure，无额外叠加层）",
               len(figure.axes) <= 3, f"axes={len(figure.axes)}")
        report["executed"]["publication_export"] = True
    except Exception as exc:  # noqa: BLE001 - 导出失败要如实记录
        record("出版导出图不含定位器", False, f"{type(exc).__name__}: {exc}")
        report["executed"]["publication_export"] = False
    report["executed"]["blender_export"] = False

    report["results"] = results
    report["passed"] = sum(1 for item in results if item["ok"])
    report["failed"] = sum(1 for item in results if not item["ok"])
    (args.output_dir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"通过 {report['passed']} 项，失败 {report['failed']} 项", flush=True)
    if args.hold:
        QTest.qWait(60000)
    window.close()
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
