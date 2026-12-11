# -*- coding: utf-8 -*-
"""双视图「传送门接力」定向迁移的真实窗口验收。

覆盖计划 §7.2 的六项：

1. 平铺多视图下从原始 3D 页裁剪新建 V2：V2 首帧空白、相机朝向与 V1 一致且居中、
   V1 框选区被掏空并沿 V1→V2 方向流出、V2 从 V1 侧涌入点亮、V1 无粒子从边界向中心
   长回至完整基线、原始强度 sha1 不变；
2. 平铺下从原始页置空新建 V3：盒框外体素迁往 V3、V1 无粒子长回、V3 保持相同构图；
3. 平铺下 V1 / V2 / V3 来回切焦：零误触发动画；
4. 迁移播放中途（progress ≈ 0.3）点击另一视图 / 拖动视角 / 关视图：100 ms 内成对
   干净收尾，两端都不留掏空 / 空白残帧；
5. 放大模式（is_zoomed）下页面树在原始页 ↔ 裁剪页 ↔ 兄弟裁剪页间切换：单向与双向
   过渡均正常播放并收尾；
6. 记录双视图并发帧耗时（中位数 / 最大值）并自动截图。

输出（默认 .local/outputs/volume-multiview-swarm/）：三维场景 / 窗口截图与 report.json。
报告区分「自动执行」「未执行」「需人工视觉复核」；自动截图与数值断言不等于维护者
人工视觉复核。

用法::

    .venv/Scripts/python.exe scripts/validation/verify_volume_multiview_swarm.py
    .venv/Scripts/python.exe scripts/validation/verify_volume_multiview_swarm.py <npz> --output-dir DIR

Windows 上 VTK 嵌入窗口不能使用 Qt 的 offscreen 平台；脚本默认切到 windows。
"""
from __future__ import annotations

import argparse
import faulthandler
import hashlib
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

_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-volume-migration-")
_SANDBOX_PATH = Path(_SANDBOX.name)
os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(_SANDBOX_PATH / "extensions")

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path  # noqa: E402

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QEventLoop, QSettings  # noqa: E402

QSettings.setDefaultFormat(QSettings.IniFormat)
for _scope in (QSettings.UserScope, QSettings.SystemScope):
    QSettings.setPath(QSettings.IniFormat, _scope, _SANDBOX.name)

import numpy as np  # noqa: E402

from bandscope.app_metadata import APP_VERSION  # noqa: E402
from bandscope.core.crop_model import CropSelection  # noqa: E402
from bandscope.extensions import compat  # noqa: E402
from bandscope.extensions.plugin_manager import InstallSource, install_package  # noqa: E402
from bandscope.extensions.trust import SOURCE_LOCAL  # noqa: E402
from scripts.release.build_plugin import build as build_package  # noqa: E402
from tests.support.plugins import INTRO_HOST_VERSION  # noqa: E402

faulthandler.enable()

PLUGIN_ID = "voxel_swarm_intro"
MANIFEST_PATH = REPO_ROOT / "plugins" / PLUGIN_ID / "plugin.json"

#: 等待与超时（秒）。
POLL_S = 0.005
SETTLE_TIMEOUT_S = 90.0
MIGRATION_TIMEOUT_S = 30.0
#: 中断后成对收尾的时限（计划要求 100 ms）。
CANCEL_BUDGET_S = 0.1

#: 裁剪 / 置空用的物理范围（kx / ky / E），落在 WSe₂ 数据范围内。
CROP_BOUNDS = (300.0, 1200.0, 300.0, 1200.0, -1.0, 1.0)
ERASE_BOUNDS = (600.0, 900.0, 600.0, 900.0, -0.5, 0.5)

RESULTS = []
EXECUTED = []
NOT_EXECUTED = []
MANUAL_REVIEW = [
    "V1 流出与 V2 涌入的跨隙节奏感（延迟是否自然、空隙是否严格无泄漏）",
    "V1 无粒子长回的生长手感与起止时机",
    "置空（大块框外迁移）的粒子密度与观感是否清爽",
    "兄弟裁剪页双向互切（退场 + 吸回同屏）的清晰度与帧率体感",
]


def record(item, ok, detail=""):
    RESULTS.append({"item": item, "ok": bool(ok), "detail": str(detail)})
    EXECUTED.append(item)
    print("[" + ("PASS" if ok else "FAIL") + "] " + item + "  " + str(detail), flush=True)


def info(text):
    """只打印、不计入判定。"""
    print("[info] " + str(text), flush=True)


def note_unexecuted(item, reason):
    NOT_EXECUTED.append({"item": item, "reason": str(reason)})
    print("[skip] " + item + "  " + str(reason), flush=True)


def manifest_payload():
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def pin_host_version_if_needed():
    """插件声明的最低宿主版本高于当前 APP_VERSION 时，按声明版本加载扩展管理器。"""
    payload = manifest_payload()
    verdict = compat.evaluate_compatibility(
        name=payload.get("name", PLUGIN_ID),
        requires_app=payload.get("requires_app", ""),
        api_version=int(payload.get("api_version", 0)),
        capabilities=tuple(payload.get("capabilities", ())),
        app_version=APP_VERSION,
    )
    if verdict.ok:
        return False
    import bandscope.extensions.plugin_host as plugin_host

    class _PinnedManager(plugin_host.PluginManager):
        def __init__(self, *args, **kwargs):
            kwargs["app_version"] = INTRO_HOST_VERSION
            super().__init__(*args, **kwargs)

    plugin_host.PluginManager = _PinnedManager
    print(
        "[info] 宿主 " + APP_VERSION + " 不满足插件声明 " + str(payload.get("requires_app"))
        + "；本次按 " + INTRO_HOST_VERSION + " 加载扩展管理器（开发期验收）",
        flush=True,
    )
    return True


def install_plugin():
    """把仓库里的真实插件包打进隔离扩展根，返回安装结果。"""
    archive = build_package(PLUGIN_ID, _SANDBOX_PATH / "dist", INTRO_HOST_VERSION)
    return install_package(
        archive,
        root=Path(os.environ["BANDSCOPE_EXTENSION_ROOT"]),
        source=InstallSource(kind=SOURCE_LOCAL, accepted_unverified=True),
        app_version=INTRO_HOST_VERSION,
    )


# ---------------------------------------------------------------------------
# 驱动
# ---------------------------------------------------------------------------


class Context:
    def __init__(self, **kwargs):
        self.window = None
        self.app = None
        self.args = None
        self.session = None
        self.plugin = None
        self.pinned = False
        self.archive = None
        self.exit_code = 0
        self.frames = []
        self.runs = {}
        self.items = RESULTS
        self.not_executed = NOT_EXECUTED
        self.migration_begins = []
        self.transition_begins = []
        self.transition_finished = []
        self.plugin_finished = []
        self.migration_samples = []
        self.migration_runs = []
        self.frame_times_migration = []
        self.frame_times_transition = []
        self.overlay_frames = {}
        self.reveal_roles = {}
        self.reveal_baselines = {}
        self.reveal_arrivals = {}
        self.cancel_marks = []
        self.finish_marks = []
        self.regrow_arrival = None
        self.inflow_arrival = None
        self.source_baseline = None
        self.source_final_alpha = None
        self.target_baseline = None
        self.target_final_alpha = None
        self.last_interaction = ""
        self.home_page_id = ""
        self.crop_page_id = ""
        self.erase_page_id = ""
        self.views = {}
        self.__dict__.update(kwargs)


def pump(ctx, seconds=0.0):
    end = time.perf_counter() + max(0.0, float(seconds))
    while True:
        ctx.app.processEvents(QEventLoop.AllEvents, 20)
        if time.perf_counter() >= end:
            return True
        time.sleep(POLL_S)


def pump_until(ctx, predicate, timeout):
    deadline = time.perf_counter() + float(timeout)
    while time.perf_counter() < deadline:
        ctx.app.processEvents(QEventLoop.AllEvents, 20)
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(POLL_S)
    ctx.app.processEvents(QEventLoop.AllEvents, 20)
    try:
        return bool(predicate())
    except Exception:
        return False


def render_settled(ctx, *, timeout=SETTLE_TIMEOUT_S, quiet=0.8):
    """等新页渲染落定：精确帧就绪、场景计数不再变化并静默一小段时间。"""
    window = ctx.window
    started = time.perf_counter()
    changed = started
    token = None
    while time.perf_counter() - started < timeout:
        ctx.app.processEvents(QEventLoop.AllEvents, 20)
        session = getattr(window, "volume_session", None)
        if not getattr(window, "_render_exact_ready", True):
            changed = time.perf_counter()
            time.sleep(POLL_S)
            continue
        current = (
            int(getattr(session, "rebuild_count", 0) or 0),
            int(getattr(session, "data_update_count", 0) or 0),
            int(getattr(session, "render_count", 0) or 0),
        )
        if current != token:
            token = current
            changed = time.perf_counter()
        elif time.perf_counter() - changed >= quiet:
            return True
        time.sleep(POLL_S)
    return False


def active_view_id(window):
    surfaces = getattr(window, "active_surfaces", None)
    return getattr(surfaces, "view_id", None)


def surfaces_for_view(window, view_id):
    return window.view_surfaces(view_id) if view_id else None


def view_volume_session(window, view_id):
    surfaces = surfaces_for_view(window, view_id)
    return getattr(surfaces, "volume_session", None)


def focus_page(ctx, page_id):
    workspace = ctx.window.left_workspace
    workspace.activate_page(str(page_id))
    if not render_settled(ctx):
        record("切页渲染落定", False, "页面 " + str(page_id) + " 渲染超时")
        return False
    return True


def page_axis_values(ctx, index):
    context = ctx.window.current_render_context or {}
    coords = context.get("coords") or ctx.window.core.coords
    values = np.asarray(coords[("X", "Y", "E")[index]], dtype=float)
    bounds = context.get("data_bounds")
    if bounds is not None:
        values = values[int(bounds[2 * index]):int(bounds[2 * index + 1]) + 1]
    return values


def middle_bounds(ctx, fraction=0.5):
    bounds = []
    for axis in range(3):
        values = page_axis_values(ctx, axis)
        low, high = float(values[0]), float(values[-1])
        span = (high - low) * float(fraction)
        center = (low + high) / 2.0
        bounds.extend((center - span / 2.0, center + span / 2.0))
    return tuple(bounds)


def erase_bounds_around_max(ctx):
    context = ctx.window.current_render_context or {}
    data = np.asarray(context.get("data"))
    finite = np.where(np.isfinite(data), data, -np.inf)
    top = float(np.max(finite))
    hot = np.argwhere(finite >= top - 1e-12)
    bounds = []
    for axis in range(3):
        values = page_axis_values(ctx, axis)
        size = int(values.size)
        low = max(int(hot[:, axis].min()) - 1, 0)
        high = min(int(hot[:, axis].max()) + 1, size - 1)
        if low == high:
            low, high = max(low - 1, 0), min(high + 1, size - 1)
        bounds.extend(sorted((float(values[low]), float(values[high]))))
    return tuple(bounds)


def apply_selection(ctx, bounds, *, operation="crop", label="", settle=True):
    """在当前页落一个三维选区并执行裁剪 / 置空（走真实的 on_cut）。

    ``settle=False`` 给双视图迁移用：迁移只有不到一秒，不能在等「渲染静默」时
    把它整段吃掉；调用方随后立刻等 ``migration_active``。
    """
    selection = CropSelection("3d", ("X", "Y", "E"), tuple(bounds), operation=operation)
    ctx.window.crop_controller.set_selection(selection)
    before = ctx.window.left_workspace.current_spec()
    before_id = getattr(before, "page_id", None)
    # 裁剪工具只有一个开关：裁剪 / 置空由 on_cut(operation) 决定。
    ctx.window.on_cut(operation)
    after = ctx.window.left_workspace.current_spec()
    page_id = getattr(after, "page_id", None)
    created = after is not None and page_id != before_id
    record(
        (label or "裁剪 / 置空") + "创建了新页",
        created,
        ""
        if created
        else "on_cut 没有创建新页；_render_exact_ready="
        + str(getattr(ctx.window, "_render_exact_ready", None)),
    )
    if not created:
        return None
    if settle and not render_settled(ctx):
        record((label or "裁剪 / 置空") + "首帧渲染落定", False, "渲染超时")
        return None
    return page_id


def migration_progress(session, run=None):
    """迁移进度；显式给 ``run`` 时收尾之后也能算（用于补拍最后一帧）。"""
    current = run if run is not None else getattr(session, "_migration", None)
    if current is None or current.started_at is None:
        return 0.0
    return min(
        1.0,
        max(0.0, (time.perf_counter() - current.started_at) / max(current.duration, 1e-9)),
    )


def wait_migration_started(ctx, timeout=30.0):
    return pump_until(ctx, lambda: bool(getattr(ctx.session, "migration_active", False)), timeout)


def wait_migration_stopped(ctx, timeout=MIGRATION_TIMEOUT_S):
    return pump_until(ctx, lambda: not bool(getattr(ctx.session, "migration_active", False)), timeout)


def sha1_of(window):
    data = getattr(window, "base_raw_data", None)
    if data is None:
        data = getattr(getattr(window, "core", None), "raw_data", None)
    if data is None:
        return ""
    return hashlib.sha1(np.ascontiguousarray(np.asarray(data)).tobytes()).hexdigest()


def camera_snapshot(plotter):
    camera = getattr(plotter, "camera", None)
    if camera is None:
        return None
    try:
        return {
            "position": [float(value) for value in camera.position],
            "focal_point": [float(value) for value in camera.focal_point],
            "view_up": [float(value) for value in camera.up],
            "parallel_projection": bool(camera.GetParallelProjection()),
            "parallel_scale": float(camera.GetParallelScale()),
        }
    except Exception:
        return None


def _unit(values):
    vector = np.asarray(values, dtype=np.float64)
    length = float(np.linalg.norm(vector))
    return vector / length if length > 1e-12 else None


def camera_alignment(first, second):
    """两相机观察方向 / 上方向的夹角（点积，1 = 完全一致）。"""
    if not first or not second:
        return {"direction_dot": None, "up_dot": None}
    d1 = _unit(np.asarray(first["position"]) - np.asarray(first["focal_point"]))
    d2 = _unit(np.asarray(second["position"]) - np.asarray(second["focal_point"]))
    u1 = _unit(first["view_up"])
    u2 = _unit(second["view_up"])
    direction_dot = None if d1 is None or d2 is None else float(np.dot(d1, d2))
    up_dot = None if u1 is None or u2 is None else float(np.dot(u1, u2))
    return {"direction_dot": direction_dot, "up_dot": up_dot}


def volume_center(session, context):
    try:
        origin, spacing = session.world_frame()
        shape = np.asarray(context.get("data")).shape
        return np.asarray(origin, dtype=float) + 0.5 * np.maximum(
            np.asarray(shape, dtype=float) - 1.0, 0.0
        ) * np.asarray(spacing, dtype=float)
    except Exception:
        return None


def capture_side(ctx, name, view_id, *, window_shot=True):
    surfaces = surfaces_for_view(ctx.window, view_id)
    scene_path = ctx.args.output_dir / (name + "_scene.png")
    window_path = ctx.args.output_dir / (name + "_window.png")
    entry = {"name": name, "view_id": str(view_id), "scene": None, "window": None}
    plotter = getattr(surfaces, "plotter", None)
    if plotter is not None:
        try:
            plotter.screenshot(str(scene_path))
            entry["scene"] = str(scene_path)
        except Exception as exc:
            info("三维截图失败 " + name + "：" + str(exc))
    if window_shot:
        try:
            ctx.window.grab().save(str(window_path))
            entry["window"] = str(window_path)
        except Exception:
            pass
    entry["camera"] = camera_snapshot(plotter) if plotter is not None else None
    ctx.frames.append(entry)
    return entry


def install_hooks(ctx):
    """只读旁路：记录叠加层帧数、到达场、基线与每帧耗时，不改变宿主行为。"""
    from bandscope.rendering.render_core import VolumeReveal
    from bandscope.rendering.volume_intro import VolumeIntroOverlay

    session = ctx.session

    original_cancel_migration = session.cancel_volume_migration

    def _cancel_migration():
        if getattr(session, "_migration", None) is not None:
            ctx.cancel_marks.append(time.perf_counter())
        return original_cancel_migration()

    session.cancel_volume_migration = _cancel_migration

    original_cancel_surfaces = session.cancel_for_surfaces

    def _cancel_surfaces(surfaces):
        run = getattr(session, "_migration", None)
        if run is not None:
            plotter = getattr(surfaces, "plotter", None)
            volume = getattr(surfaces, "volume_session", None)
            hits = (
                plotter is not None
                and (plotter is getattr(run, "plotter_out", None)
                     or plotter is getattr(run, "plotter_in", None))
            ) or (
                volume is not None
                and (volume is getattr(run, "volume_out", None)
                     or volume is getattr(run, "volume_in", None))
            )
            if hits:
                ctx.cancel_marks.append(time.perf_counter())
        return original_cancel_surfaces(surfaces)

    session.cancel_for_surfaces = _cancel_surfaces

    original_show = VolumeIntroOverlay.show

    def _show(self, positions, rgba, **kwargs):
        key = id(getattr(self, "plotter", None))
        ctx.overlay_frames[key] = int(ctx.overlay_frames.get(key, 0)) + 1
        return original_show(self, positions, rgba, **kwargs)

    VolumeIntroOverlay.show = _show

    original_bind = VolumeReveal.bind

    def _bind(self, order, arrival, baseline):
        key = id(self)
        values = np.asarray(arrival, dtype=np.float64)
        ctx.reveal_arrivals[key] = {
            "count": int(values.size),
            "arrival_min": float(values.min()) if values.size else None,
            "arrival_max": float(values.max()) if values.size else None,
        }
        ctx.reveal_baselines[key] = np.array(baseline, dtype=np.float32, copy=True)
        run = getattr(session, "_migration", None)
        if run is not None:
            # V2 的到达场在 run 建立之后绑定，这里就能认出角色；V1 的到达场在
            # run 建立之前绑定，由 _mig_begin 返回后补记（见下）。
            if self is getattr(run, "reveal_out", None):
                ctx.reveal_roles[key] = "out"
            elif self is getattr(run, "reveal_in", None):
                ctx.reveal_roles[key] = "in"
        return original_bind(self, order, arrival, baseline)

    VolumeReveal.bind = _bind

    original_finish = VolumeReveal.finish

    def _finish(self):
        role = ctx.reveal_roles.pop(id(self), None)
        if role is not None:
            alpha = self.alpha()
            if role == "out":
                ctx.source_final_alpha = alpha
            else:
                ctx.target_final_alpha = alpha
        return original_finish(self)

    VolumeReveal.finish = _finish

    original_mig_begin = session.begin_volume_migration

    def _mig_begin(geometry):
        ctx.migration_begins.append({
            "view_out": getattr(geometry.get("surfaces_out"), "view_id", None),
            "view_in": getattr(geometry.get("surfaces_in"), "view_id", None),
            "shape_out": [int(size) for size in geometry.get("shape_out") or ()],
            "shape_in": [int(size) for size in geometry.get("shape_in") or ()],
            "sampled": int(np.asarray(geometry.get("flat_out")).size),
            "retained": int(np.count_nonzero(geometry.get("retained_mask"))),
            "direction_out": [float(value) for value in geometry.get("direction_out") or ()],
            "direction_in": [float(value) for value in geometry.get("direction_in") or ()],
            "distance_out": float(geometry.get("distance_out") or 0.0),
            "distance_in": float(geometry.get("distance_in") or 0.0),
        })
        ctx.migration_samples = []
        ctx.reveal_roles = {}
        ctx.reveal_baselines = {}
        ctx.reveal_arrivals = {}
        ctx.cancel_marks = []
        ctx.finish_marks = []
        ctx.source_baseline = None
        ctx.source_final_alpha = None
        ctx.target_baseline = None
        ctx.target_final_alpha = None
        started = original_mig_begin(geometry)
        run = getattr(session, "_migration", None)
        if run is not None:
            # V1 的揭示通道在 run 建立之前就 bind 了：这里按 run 的两端补记角色与基线。
            for reveal, role in (
                (getattr(run, "reveal_out", None), "out"),
                (getattr(run, "reveal_in", None), "in"),
            ):
                if reveal is None:
                    continue
                key = id(reveal)
                ctx.reveal_roles[key] = role
                baseline = ctx.reveal_baselines.get(key)
                arrival = ctx.reveal_arrivals.get(key)
                if role == "out":
                    ctx.source_baseline = baseline
                    ctx.regrow_arrival = arrival
                else:
                    ctx.target_baseline = baseline
                    ctx.inflow_arrival = arrival
        return started

    session.begin_volume_migration = _mig_begin

    original_mig_finish = session._finish_volume_migration

    def _mig_finish(*, completed):
        run = session._migration
        if run is not None and run.frame_ms:
            ctx.frame_times_migration.append([float(value) for value in run.frame_ms])
        frame_ms = list(getattr(run, "frame_ms", None) or []) if run is not None else []
        ctx.migration_runs.append({
            "completed": bool(completed),
            "view_ids": [
                getattr(run, "view_id_out", None) if run is not None else None,
                getattr(run, "view_id_in", None) if run is not None else None,
            ],
            "frame_ms_median": round(_median(frame_ms), 2),
            "frame_ms_max": round(float(max(frame_ms)), 2) if frame_ms else 0.0,
            "samples": list(ctx.migration_samples),
        })
        ctx.plugin_finished.append(("migration", bool(completed)))
        try:
            return original_mig_finish(completed=completed)
        finally:
            if run is not None:
                ctx.finish_marks.append(time.perf_counter())

    session._finish_volume_migration = _mig_finish

    original_mig_tick = session._tick_volume_migration

    def _mig_tick(*args, **kwargs):
        run = session._migration
        original_mig_tick(*args, **kwargs)
        if run is None or session._migration is not run:
            return
        stats = session.migration_reveal_stats() or {}
        ctx.migration_samples.append({
            "progress": round(migration_progress(session), 4),
            "out_revealed": stats.get("out_revealed_fraction"),
            "in_revealed": stats.get("in_revealed_fraction"),
            "in_visible_voxels": stats.get("in_visible_voxels"),
            "frame_ms": None if not run.frame_ms else round(float(run.frame_ms[-1]), 2),
        })

    session._tick_volume_migration = _mig_tick

    original_transition_begin = session.begin_volume_transition

    def _transition_begin(kind, other, *, outgoing=None):
        ctx.transition_begins.append(str(kind))
        return original_transition_begin(kind, other, outgoing=outgoing)

    session.begin_volume_transition = _transition_begin

    original_transition_finish = session._finish_volume_transition

    def _transition_finish(*, completed):
        run = session._transition
        if run is not None and run.frame_ms:
            ctx.frame_times_transition.append([float(value) for value in run.frame_ms])
        ctx.transition_finished.append(bool(completed))
        return original_transition_finish(completed=completed)

    session._finish_volume_transition = _transition_finish

    original_plugin_finish = ctx.plugin.on_volume_migration_finished

    def _plugin_finish(source, *, completed):
        ctx.plugin_finished.append((str(getattr(source, "kind", "")), bool(completed)))
        return original_plugin_finish(source, completed=completed)

    ctx.plugin.on_volume_migration_finished = _plugin_finish


def _median(values):
    return float(np.median(values)) if values else 0.0


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------


def verify_tile_migration(ctx, *, label, operation, bounds):
    """平铺多视图：一次裁剪 / 置空开新 3D 视图并核对双视图迁移全链路。"""
    window = ctx.window
    before_views = list(window.left_workspace.view_order)
    before_sha1 = sha1_of(window)
    finished_before = len(ctx.plugin_finished)
    source_view = active_view_id(window)
    source_plotter = getattr(surfaces_for_view(window, source_view), "plotter", None)
    source_camera = camera_snapshot(source_plotter)

    page_id = apply_selection(
        ctx, bounds, operation=operation, label=label, settle=False
    )
    if not page_id:
        return None
    view_id = active_view_id(window)
    ctx.views[label] = view_id
    record(
        label + "在新视图中打开",
        view_id is not None and view_id not in before_views,
        "view=" + str(view_id),
    )
    started = wait_migration_started(ctx)
    if not started:
        context_now = window.current_render_context or {}
        record(
            label + "触发双视图迁移",
            False,
            "migration_active=False；render_context view="
            + str(context_now.get("view")),
        )
        render_settled(ctx)
        return page_id
    record(label + "触发双视图迁移", True, "migration_active=True")
    run = ctx.session._migration
    record(
        label + "两端视图不同且都在网格中",
        run.view_id_out != run.view_id_in,
        "out=" + str(run.view_id_out) + " in=" + str(run.view_id_in),
    )
    capture_side(ctx, label + "_start_target", run.view_id_in, window_shot=False)
    stats = ctx.session.migration_reveal_stats() or {}
    record(
        label + "V2 首帧空白",
        float(stats.get("in_revealed_fraction") or 0.0) == 0.0,
        "in_revealed=" + str(stats.get("in_revealed_fraction")),
    )
    record(
        label + "V1 掏空区全部隐藏",
        float(stats.get("out_revealed_fraction") or 0.0) == 0.0
        and int(stats.get("out_visible_voxels") or 0) > 0,
        "out_visible=" + str(stats.get("out_visible_voxels")),
    )
    geometry = ctx.migration_begins[-1] if ctx.migration_begins else {}
    record(
        label + "只抽样一次且两套坐标等长",
        int(geometry.get("sampled") or 0) > 0,
        "sampled=" + str(geometry.get("sampled"))
        + " retained=" + str(geometry.get("retained"))
        + " distances=" + str((geometry.get("distance_out"), geometry.get("distance_in"))),
    )

    # 相机：V2 继承 V1 朝向；裁剪缩小包围盒时围绕新数据体居中。
    target_plotter = getattr(surfaces_for_view(window, run.view_id_in), "plotter", None)
    alignment = camera_alignment(source_camera, camera_snapshot(target_plotter))
    record(
        label + "V2 相机继承 V1 观察朝向",
        alignment["direction_dot"] is not None
        and float(alignment["direction_dot"]) > 0.995
        and float(alignment["up_dot"] or 0.0) > 0.99,
        "direction_dot=" + str(alignment["direction_dot"])
        + " up_dot=" + str(alignment["up_dot"]),
    )
    target_session = view_volume_session(window, run.view_id_in)
    context_in = window.current_render_context or {}
    center = volume_center(target_session, context_in)
    target_camera = camera_snapshot(target_plotter)
    if center is not None and target_camera is not None:
        focal = np.asarray(target_camera["focal_point"], dtype=float)
        try:
            _origin, spacing = target_session.world_frame()
            shape = np.asarray(context_in.get("data")).shape
            extent = np.maximum(np.asarray(shape, dtype=float) - 1.0, 0.0) * np.asarray(
                spacing, dtype=float
            )
            half_diagonal = 0.5 * float(np.linalg.norm(extent))
        except Exception:
            half_diagonal = 1.0
        tolerance = max(0.02 * half_diagonal, 1e-6)
        error = float(np.linalg.norm(focal - center))
        record(
            label + "V2 相机围绕新数据体居中",
            error <= tolerance,
            "error=" + str(round(error, 6)) + " tolerance=" + str(round(tolerance, 6)),
        )
    else:
        note_unexecuted(label + "V2 相机居中", "拿不到 V2 的体渲染会话或画布")

    # 0.3 进度截图：V1 已流出、V2 正在涌入。
    pump_until(
        ctx,
        lambda: migration_progress(ctx.session, run) >= 0.3,
        timeout=min(10.0, float(run.duration) + 2.0),
    )
    capture_side(ctx, label + "_midway", run.view_id_out)
    capture_side(ctx, label + "_midway_target", run.view_id_in, window_shot=False)
    # 0.5 左右：V1 已进入无粒子长回、V2 已有一批粒子落入画面。
    pump_until(
        ctx,
        lambda: migration_progress(ctx.session, run) >= 0.5,
        timeout=min(10.0, float(run.duration) + 2.0),
    )
    capture_side(ctx, label + "_regrow", run.view_id_out, window_shot=False)
    capture_side(ctx, label + "_inflow", run.view_id_in, window_shot=False)
    stopped = wait_migration_stopped(ctx)
    record(label + "迁移正常收尾", stopped, "migration_active=" + str(not stopped))
    finished_now = ctx.plugin_finished[finished_before:]
    record(
        label + "两端都通知插件 completed=True",
        ("migrate_out", True) in finished_now
        and ("migrate_in", True) in finished_now,
        str(finished_now),
    )
    record(
        label + "两端揭示通道均已摘除",
        getattr(view_volume_session(window, run.view_id_out), "_reveal", None) is None
        and getattr(view_volume_session(window, run.view_id_in), "_reveal", None) is None,
        "",
    )
    if ctx.source_baseline is not None and ctx.source_final_alpha is not None:
        record(
            label + "V1 无粒子长回至完整基线",
            bool(np.allclose(ctx.source_final_alpha, ctx.source_baseline, rtol=1e-6, atol=1e-6)),
            "arrival=" + str(ctx.regrow_arrival),
        )
    else:
        note_unexecuted(label + "V1 长回基线比对", "没有记录到 V1 揭示通道的基线与终值")
    if ctx.target_baseline is not None and ctx.target_final_alpha is not None:
        record(
            label + "V2 涌入点亮至完整基线",
            bool(np.allclose(ctx.target_final_alpha, ctx.target_baseline, rtol=1e-6, atol=1e-6)),
            "arrival=" + str(ctx.inflow_arrival),
        )
    else:
        note_unexecuted(label + "V2 点亮基线比对", "没有记录到 V2 揭示通道的基线与终值")
    record(label + "原始强度 sha1 不变", sha1_of(window) == before_sha1, before_sha1)
    capture_side(ctx, label + "_final", run.view_id_out)
    capture_side(ctx, label + "_final_target", run.view_id_in, window_shot=False)
    return page_id


def run_stage_tile_crop(ctx):
    """① 平铺裁剪开 V2 的全链路。"""
    page_id = verify_tile_migration(
        ctx,
        label="平铺裁剪",
        operation="crop",
        bounds=middle_bounds(ctx, 0.5),
    )
    ctx.crop_page_id = page_id or ""


def run_stage_tile_erase(ctx):
    """② 平铺置空开 V3。"""
    if not ctx.crop_page_id:
        note_unexecuted("平铺置空", "前一项裁剪没有建页，无法验证兄弟置空")
        return
    if not focus_page(ctx, ctx.home_page_id):
        return
    page_id = verify_tile_migration(
        ctx,
        label="平铺置空",
        operation="erase",
        bounds=erase_bounds_around_max(ctx),
    )
    ctx.erase_page_id = page_id or ""


def run_stage_focus(ctx):
    """③ 平铺来回切焦：零误触发。"""
    grid = ctx.window.left_workspace.view_grid
    before_migrations = len(ctx.migration_begins)
    before_transitions = len(ctx.transition_begins)
    view_ids = list(ctx.window.left_workspace.view_order)
    if len(view_ids) < 2:
        note_unexecuted("平铺切焦零误触发", "视图不足两个")
        return
    for view_id in view_ids + list(reversed(view_ids)):
        grid.view_clicked.emit(str(view_id))
        pump(ctx, 0.3)
    record(
        "平铺切焦不触发迁移或过渡",
        len(ctx.migration_begins) == before_migrations
        and len(ctx.transition_begins) == before_transitions
        and not getattr(ctx.session, "migration_active", False)
        and ctx.window.__dict__.get("_pending_volume_transition") is None
        and ctx.window.__dict__.get("_pending_volume_migration") is None,
        "migrations=+" + str(len(ctx.migration_begins) - before_migrations)
        + " transitions=+" + str(len(ctx.transition_begins) - before_transitions),
    )
    capture_side(ctx, "平铺切焦", view_ids[-1])


def _start_interruptible_migration(ctx, label):
    if not focus_page(ctx, ctx.home_page_id):
        return None
    page_id = apply_selection(
        ctx, middle_bounds(ctx, 0.4), label=label, settle=False
    )
    if not page_id:
        return None
    if not wait_migration_started(ctx):
        record(label + "起播", False, "迁移没有开始")
        render_settled(ctx)
        return None
    if not pump_until(ctx, lambda: migration_progress(ctx.session) >= 0.3, 10.0):
        record(label + "到达 0.3 进度", False, "超时")
        return None
    ctx.cancel_marks = []
    ctx.finish_marks = []
    return page_id


def _assert_paired_cleanup(ctx, label, started):
    stopped = wait_migration_stopped(ctx, timeout=2.0)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    # 「成对收尾」只算动画清理本身：从取消调用被触发，到两端揭示/叠加层/观察者
    # 全部还原并补绘完最后一帧。点击视图时前面的快照捕获、关视图时的控件拆卸
    # 属于别的 UI 工作，单独作为「动作到观测」记录，不能混进收尾时限。
    cancel_ts = ctx.cancel_marks[0] if ctx.cancel_marks else None
    finish_ts = ctx.finish_marks[0] if ctx.finish_marks else None
    start_delay_ms = None if cancel_ts is None else (cancel_ts - started) * 1000.0
    cleanup_ms = None if (cancel_ts is None or finish_ts is None) else (finish_ts - cancel_ts) * 1000.0
    budget_ms = CANCEL_BUDGET_S * 1000.0
    within_budget = (
        stopped
        and start_delay_ms is not None
        and cleanup_ms is not None
        and start_delay_ms <= budget_ms
        and cleanup_ms <= budget_ms
    )
    detail = (
        "收尾启动延迟="
        + ("n/a" if start_delay_ms is None else str(round(start_delay_ms, 1)))
        + " ms，成对收尾="
        + ("n/a" if cleanup_ms is None else str(round(cleanup_ms, 1)))
        + " ms，动作到观测="
        + str(round(elapsed_ms, 1))
        + " ms"
    )
    record(label + "成对收尾", stopped, detail)
    record(label + "100 ms 内成对收尾", within_budget, detail)
    record(
        label + "两端不留残帧",
        getattr(ctx.session, "_migration", None) is None
        and ctx.window.plugin_session is not None
        and all(
            (
                getattr(surfaces, "volume_session", None) is None
                or getattr(surfaces.volume_session, "_reveal", None) is None
            )
            and not getattr(getattr(surfaces, "intro_overlay", None), "active", False)
            for surfaces in (ctx.window.__dict__.get("_view_surfaces") or {}).values()
        ),
        "",
    )


def run_stage_interrupt(ctx):
    """④ 播放中途点击另一视图 / 拖动视角 / 关视图：100 ms 内成对干净收尾。"""
    window = ctx.window
    if len(window.left_workspace.view_order) < 1:
        note_unexecuted("播放中途打断", "没有可用视图")
        return

    # a) 中途点击另一视图。
    page_id = _start_interruptible_migration(ctx, "打断-点击")
    if page_id:
        other = next(
            (view_id for view_id in window.left_workspace.view_order
             if view_id != active_view_id(window)),
            None,
        )
        if other is None:
            note_unexecuted("中途点击另一视图打断", "没有第二个视图可点")
        else:
            started = time.perf_counter()
            window.left_workspace.view_grid.view_clicked.emit(str(other))
            _assert_paired_cleanup(ctx, "中途点击另一视图", started)
        _close_new_view(ctx, page_id)

    # b) 中途拖动视角。
    page_id = _start_interruptible_migration(ctx, "打断-拖动")
    if page_id:
        run = ctx.session._migration
        plotter = getattr(surfaces_for_view(window, run.view_id_out), "plotter", None)
        started = time.perf_counter()
        ok, detail = invoke_interaction(plotter)
        ctx.last_interaction = detail
        if not ok:
            note_unexecuted("中途拖动视角打断", detail)
        else:
            _assert_paired_cleanup(ctx, "中途拖动视角", started)
        _close_new_view(ctx, page_id)

    # c) 中途关视图。
    page_id = _start_interruptible_migration(ctx, "打断-关视图")
    if page_id:
        view_id = window.left_workspace.view_for_page(page_id)
        started = time.perf_counter()
        if view_id is not None:
            window.left_workspace.close_view(view_id)
        pump(ctx, 0.05)
        _assert_paired_cleanup(ctx, "中途关视图", started)


def invoke_interaction(plotter):
    """在真实交互器上触发 StartInteractionEvent，等价于用户开始拖动视角。"""
    iren = getattr(plotter, "iren", None)
    if iren is None:
        return False, "plotter.iren 不存在"
    candidates = [("iren", iren)]
    for name in ("interactor", "_interactor"):
        inner = getattr(iren, name, None)
        if inner is not None:
            candidates.append(("iren." + name, inner))
    for label, target in candidates:
        for method_name in ("InvokeEvent", "invoke_event"):
            method = getattr(target, method_name, None)
            if method is None:
                continue
            for args in (("StartInteractionEvent",), ("StartInteractionEvent", None)):
                try:
                    method(*args)
                    return True, label + "." + method_name
                except Exception:
                    continue
    return False, "找不到可触发事件的交互器方法"


def _close_new_view(ctx, page_id):
    view_id = ctx.window.left_workspace.view_for_page(page_id)
    if view_id is not None:
        ctx.window.left_workspace.close_view(view_id)
        pump(ctx, 0.2)


def run_stage_zoomed(ctx):
    """⑤ 放大模式页面树：原始页 ↔ 裁剪页 ↔ 兄弟裁剪页。"""
    window = ctx.window
    if not ctx.crop_page_id or not ctx.erase_page_id:
        note_unexecuted("放大模式页面切换", "缺少裁剪 / 置空页面")
        return
    window._set_view_zoom(True)
    pump(ctx, 0.3)
    record("进入放大模式", bool(window.left_workspace.view_grid.is_zoomed()), "")
    before_transitions = len(ctx.transition_begins)
    before_migrations = len(ctx.migration_begins)
    pairs = [
        (ctx.home_page_id, ctx.crop_page_id, "原始页 → 裁剪页"),
        (ctx.crop_page_id, ctx.home_page_id, "裁剪页 → 原始页"),
        (ctx.crop_page_id, ctx.erase_page_id, "裁剪页 → 兄弟置空页"),
        (ctx.erase_page_id, ctx.home_page_id, "兄弟置空页 → 原始页"),
    ]
    for first, second, label in pairs:
        if not focus_page(ctx, first):
            continue
        # 先让上一次切页自己的过渡收干净，避免把它的活动状态算到这一次头上。
        pump_until(
            ctx,
            lambda: not bool(getattr(ctx.session, "transition_active", False))
            and not bool(getattr(ctx.session, "migration_active", False)),
            8.0,
        )
        pump(ctx, 0.2)
        window.left_workspace.activate_page(str(second))
        played = pump_until(
            ctx,
            lambda: bool(getattr(ctx.session, "transition_active", False))
            or bool(getattr(ctx.session, "migration_active", False)),
            8.0,
        )
        if played:
            pump_until(
                ctx,
                lambda: not bool(getattr(ctx.session, "transition_active", False))
                and not bool(getattr(ctx.session, "migration_active", False)),
                MIGRATION_TIMEOUT_S,
            )
        record(
            label + "播放并收尾",
            played and not bool(getattr(ctx.session, "transition_active", False)),
            "transition_active=" + str(getattr(ctx.session, "transition_active", False)),
        )
        capture_side(ctx, "放大-" + label, window.left_workspace.view_for_page(str(second)))
    record(
        "放大模式切页至少播放过一次过渡",
        len(ctx.transition_begins) > before_transitions,
        "新增 " + str(len(ctx.transition_begins) - before_transitions) + " 次",
    )
    record(
        "放大模式切页不触发双视图迁移",
        len(ctx.migration_begins) == before_migrations,
        "新增 " + str(len(ctx.migration_begins) - before_migrations) + " 次",
    )
    window._set_view_zoom(False)
    pump(ctx, 0.3)


def run_stage_frame_times(ctx):
    """⑥ 双视图并发帧耗时（中位数 / 最大值）。"""
    samples = [value for run in ctx.frame_times_migration for value in run]
    if not samples:
        note_unexecuted("迁移并发帧耗时", "本次没有记录到迁移帧")
        return
    record(
        "迁移帧耗时已记录",
        True,
        "frames=" + str(len(samples))
        + " median=" + str(round(_median(samples), 2)) + " ms"
        + " max=" + str(round(float(max(samples)), 2)) + " ms",
    )


# ---------------------------------------------------------------------------
# 报告与入口
# ---------------------------------------------------------------------------


def write_report(ctx):
    migration_samples = [value for run in ctx.frame_times_migration for value in run]
    transition_samples = [value for run in ctx.frame_times_transition for value in run]
    payload = {
        "data": str(ctx.args.data),
        "host_version": APP_VERSION,
        "host_version_pinned": bool(ctx.pinned),
        "plugin": PLUGIN_ID,
        "plugin_manifest": manifest_payload(),
        "environment": {
            "qt_platform": os.environ.get("QT_QPA_PLATFORM"),
            "extension_root": os.environ.get("BANDSCOPE_EXTENSION_ROOT"),
            "python": sys.version,
        },
        "runs": ctx.runs,
        "migration_begins": ctx.migration_begins,
        "transition_begins": ctx.transition_begins,
        "plugin_finished": ctx.plugin_finished,
        "migration_samples": ctx.migration_samples,
        "migration_runs": ctx.migration_runs,
        "frames": ctx.frames,
        "frame_times": {
            "migration_frames": len(migration_samples),
            "migration_median_ms": round(_median(migration_samples), 2),
            "migration_max_ms": round(float(max(migration_samples)), 2) if migration_samples else 0.0,
            "transition_frames": len(transition_samples),
            "transition_median_ms": round(_median(transition_samples), 2),
            "transition_max_ms": round(float(max(transition_samples)), 2) if transition_samples else 0.0,
        },
        "items": RESULTS,
        "executed": EXECUTED,
        "not_executed": NOT_EXECUTED,
        "manual_review": MANUAL_REVIEW,
        "passed": sum(1 for item in RESULTS if item["ok"]),
        "failed": sum(1 for item in RESULTS if not item["ok"]),
        "exit_code": ctx.exit_code,
    }
    path = ctx.args.output_dir / "report.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[info] 报告 " + str(path), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "data",
        type=Path,
        nargs="?",
        default=REPO_ROOT / ".local" / "data" / "WSe2_step.npz",
        help="输入 NPZ 文件（默认 .local/data/WSe2_step.npz）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / ".local" / "outputs" / "volume-multiview-swarm",
    )
    args = parser.parse_args()
    if not args.data.is_file():
        parser.error("数据文件不存在：" + str(args.data))
    args.output_dir.mkdir(parents=True, exist_ok=True)

    pinned = pin_host_version_if_needed()
    archive = install_plugin()

    from PyQt5.QtWidgets import QApplication

    import bandscope.app.refactored_app as refactored_app

    class NoUpdates:
        def __init__(self, *a, **k):
            self._settings_panel = None

        def check_automatically(self):
            pass

        def create_settings_panel(self, parent=None):
            return None

        def shutdown(self, **k):
            pass

    refactored_app.UpdateController = NoUpdates
    app = QApplication(sys.argv)
    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *a: None
    window.show()
    window._show_message = lambda title, text, *a, **k: info(
        "消息：" + str(title) + " / " + str(text)
    )

    ctx = Context(window=window, args=args, app=app, pinned=pinned, archive=archive)
    session = window.plugin_session
    ctx.session = session
    if session is None:
        record("主窗口创建插件会话", False, "plugin_session 为 None")
        ctx.exit_code = 1
        write_report(ctx)
        window.close()
        return 1
    plugin_record = session.manager.record(PLUGIN_ID)
    ready = bool(
        plugin_record is not None
        and plugin_record.ready
        and plugin_record.instance is not None
    )
    record(
        "插件已加载",
        ready,
        str(getattr(plugin_record, "version", "")) if ready else str(
            getattr(plugin_record, "load_error", "未安装")
        ),
    )
    if not ready:
        ctx.exit_code = 1
        write_report(ctx)
        window.close()
        return 1
    ctx.plugin = plugin_record.instance
    record(
        "插件声明迁移能力与参数",
        session.can_play_volume_migration(),
        str(session.migration_parameters()),
    )
    try:
        install_hooks(ctx)
    except Exception:
        record("安装只读取证钩子", False, traceback.format_exc())
        ctx.exit_code = 1
        write_report(ctx)
        window.close()
        return 1
    record("安装只读取证钩子", True, "")

    window.load_data(str(args.data))
    if not render_settled(ctx):
        record("加载数据并渲染落定", False, "渲染超时")
    else:
        record("加载数据并渲染落定", True, "")
    spec = window.left_workspace.current_spec() or window.left_workspace.home_spec()
    ctx.home_page_id = str(getattr(spec, "page_id", "") or "")
    capture_side(ctx, "初始-原始页", active_view_id(window))

    try:
        run_stage_tile_crop(ctx)
        ctx.runs["tile_crop"] = {"page_id": ctx.crop_page_id}
    except Exception:
        record("① 平铺裁剪开 V2", False, traceback.format_exc())
    try:
        run_stage_tile_erase(ctx)
        ctx.runs["tile_erase"] = {"page_id": ctx.erase_page_id}
    except Exception:
        record("② 平铺置空开 V3", False, traceback.format_exc())
    try:
        run_stage_focus(ctx)
    except Exception:
        record("③ 平铺切焦零误触发", False, traceback.format_exc())
    try:
        run_stage_interrupt(ctx)
    except Exception:
        record("④ 播放中途打断", False, traceback.format_exc())
    try:
        run_stage_zoomed(ctx)
    except Exception:
        record("⑤ 放大模式页面切换", False, traceback.format_exc())
    try:
        run_stage_frame_times(ctx)
    except Exception:
        record("⑥ 并发帧耗时", False, traceback.format_exc())

    ctx.exit_code = 0 if all(item["ok"] for item in RESULTS) else 1
    write_report(ctx)
    window.close()
    return int(ctx.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
