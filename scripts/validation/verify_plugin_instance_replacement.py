# -*- coding: utf-8 -*-
"""方向 E 首轮：真实窗口里由宿主内部入口替换单个插件实例的验收。

覆盖计划的三项：

1. 积分分析：旧实例的结果页保留；已完成但未投递的旧信号只清理自己的记录；
   新实例的任务正常完成并登记到来源页；面板数量不变；替换不切页、不写登记表。
2. 超时与重试：目标任务不响应取消时只报告仍在退出，旧实例留着安全收尾，
   任务真正结束后重试成功并挂回一份面板。
3. 双视图迁移：迁移播放中替换蜂群插件，两端体素恢复、叠加层与定时器清理、
   旧设置窗口关闭、旧实例恰好释放一次；第二个插件的面板、任务继续可用，
   当前视图不变；新实例可以再迁移一次。

输出（默认 .local/outputs/plugin-instance-replacement/）：窗口截图与 report.json。
报告区分「自动执行」「未执行」「需人工视觉复核」；自动截图与数值断言不等于维护者
人工视觉复核。

用法::

    .venv/Scripts/python.exe scripts/validation/verify_plugin_instance_replacement.py
    .venv/Scripts/python.exe scripts/validation/verify_plugin_instance_replacement.py <npz> --output-dir DIR

Windows 上 VTK 嵌入窗口不能使用 Qt 的 offscreen 平台；脚本默认切到 windows。
"""
from __future__ import annotations

import argparse
import faulthandler
import json
import os
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "windows" if sys.platform == "win32" else "xcb")

_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-instance-replacement-")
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
from bandscope.extensions.api import AnalysisCurve1D  # noqa: E402
from bandscope.extensions.plugin_manager import InstallSource, install_package  # noqa: E402
from bandscope.extensions.plugin_settings_dialog import PluginSettingsDialog  # noqa: E402
from bandscope.extensions.trust import SOURCE_LOCAL  # noqa: E402
from scripts.release.build_plugin import build as build_package  # noqa: E402
from scripts.validation._common import create_axis_slice  # noqa: E402
from tests.support.plugins import INTRO_HOST_VERSION  # noqa: E402

faulthandler.enable()

ANALYSIS_ID = "integral_demo"
APPEARANCE_ID = "flat_band_opacity"
SWARM_ID = "voxel_swarm_intro"
PLUGIN_IDS = (ANALYSIS_ID, APPEARANCE_ID, SWARM_ID)

#: 等待与超时（秒）。
POLL_S = 0.005
SETTLE_TIMEOUT_S = 120.0
MIGRATION_TIMEOUT_S = 30.0

RESULTS = []
EXECUTED = []
NOT_EXECUTED = []
MANUAL_REVIEW = [
    "三维画面（两端体素恢复、迁移收尾观感）需在 OpenGL 可用的桌面会话里复核",
    "替换瞬间外观页卡片是否有可见跳变（新旧面板交接）",
    "迁移被替换打断时两端画面的收尾观感",
    "旧设置窗口被关闭是否突兀",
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


def manifest_payload(plugin_id):
    return json.loads(
        (REPO_ROOT / "plugins" / plugin_id / "plugin.json").read_text(encoding="utf-8")
    )


def pin_host_version_if_needed():
    """插件声明的最低宿主版本高于当前 APP_VERSION 时，按声明版本加载扩展管理器。"""
    payload = manifest_payload(SWARM_ID)
    verdict = compat.evaluate_compatibility(
        name=payload.get("name", SWARM_ID),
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


def install_plugin(plugin_id):
    """把仓库里的真实插件包打进隔离扩展根。"""
    app_version = INTRO_HOST_VERSION if plugin_id == SWARM_ID else APP_VERSION
    archive = build_package(plugin_id, _SANDBOX_PATH / "dist", app_version)
    return install_package(
        archive,
        root=Path(os.environ["BANDSCOPE_EXTENSION_ROOT"]),
        source=InstallSource(kind=SOURCE_LOCAL, accepted_unverified=True),
        app_version=app_version,
    )


class Context:
    def __init__(self, **kwargs):
        self.window = None
        self.app = None
        self.args = None
        self.session = None
        self.pinned = False
        self.archives = {}
        self.exit_code = 0
        self.frames = []
        self.panels = {}
        self.home_page_id = ""
        self.slice_page_id = ""
        self.registry_before = None
        self.registry_after = None
        self.__dict__.update(kwargs)


# ---------------------------------------------------------------------------
# 驱动
# ---------------------------------------------------------------------------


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


def apply_selection(ctx, bounds, *, operation="crop", label="", settle=True):
    """在当前页落一个三维选区并执行裁剪 / 置空（走真实的 on_cut）。"""
    selection = CropSelection("3d", ("X", "Y", "E"), tuple(bounds), operation=operation)
    ctx.window.crop_controller.set_selection(selection)
    before = ctx.window.left_workspace.current_spec()
    before_id = getattr(before, "page_id", None)
    ctx.window.on_cut(operation)
    after = ctx.window.left_workspace.current_spec()
    page_id = getattr(after, "page_id", None)
    created = after is not None and page_id != before_id
    if not created:
        record((label or "裁剪") + "创建了新页", False, "on_cut 没有创建新页")
        return None
    if settle and not render_settled(ctx):
        record((label or "裁剪") + "首帧渲染落定", False, "渲染超时")
        return None
    return page_id


def migration_progress(session, run=None):
    current = run if run is not None else getattr(session, "_migration", None)
    if current is None or current.started_at is None:
        return 0.0
    return min(
        1.0,
        max(0.0, (time.perf_counter() - current.started_at) / max(current.duration, 1e-9)),
    )


def wait_migration_started(ctx, timeout=30.0):
    return pump_until(ctx, lambda: bool(getattr(ctx.session, "migration_active", False)), timeout)


def result_specs(window):
    return [
        spec
        for spec in window.left_workspace.page_specs.values()
        if spec.page_kind == "plugin_curve"
    ]


def card_counts(window, session):
    page = getattr(window, "page_render", None)
    ids = list(page.extension_card_ids()) if page is not None else []
    return {
        "page_cards": {pid: ids.count(pid) for pid in PLUGIN_IDS},
        "appearance": list(session.card_ids()),
        "analysis": list(session.analysis_card_ids()),
    }


def count_release(instance):
    """包住实例的 ``release()``，返回读取已调用次数的函数。"""
    counter = {"n": 0}
    original = instance.release

    def release():
        counter["n"] += 1
        return original()

    instance.release = release
    return lambda: counter["n"]


def observer_count(plotter, event="StartInteractionEvent"):
    """画布交互器上某事件的观察者数；读不到时返回 None。"""
    iren = getattr(plotter, "iren", None)
    interactor = getattr(iren, "interactor", None) or iren
    getter = getattr(interactor, "GetObservers", None)
    if not callable(getter):
        return None
    try:
        collection = getter(event)
        return int(collection.GetNumberOfItems()) if collection is not None else 0
    except Exception:
        return None


def capture_scene(ctx, name, view_id):
    """从某个视图的三维画布存一张场景截图（窗口截图截不到原生 OpenGL 窗口）。"""
    surfaces = ctx.window.view_surfaces(view_id) if view_id else None
    plotter = getattr(surfaces, "plotter", None)
    if plotter is None:
        info("三维截图跳过 " + name + "：没有画布")
        return
    scene_path = ctx.args.output_dir / (name + "_scene.png")
    try:
        plotter.screenshot(str(scene_path))
        ctx.frames.append({"name": name, "view_id": str(view_id), "scene": str(scene_path)})
    except Exception as exc:
        info("三维截图失败 " + name + "：" + str(exc))


def capture(ctx, name):
    path = ctx.args.output_dir / (name + "_window.png")
    try:
        ctx.window.grab().save(str(path))
        ctx.frames.append({"name": name, "window": str(path)})
    except Exception as exc:
        info("窗口截图失败 " + name + "：" + str(exc))


def install_mount_capture(ctx):
    """只读旁路：按挂载顺序记下每个插件的面板，替换后新面板也记在这里。"""
    from bandscope.ui.page_render_control import RenderControlPage

    original = RenderControlPage.mount_extension_card

    def mount(self, plugin_id, title, panel):
        ctx.panels.setdefault(str(plugin_id), []).append(panel)
        return original(self, plugin_id, title, panel)

    RenderControlPage.mount_extension_card = mount


def volume_has_picture(ctx):
    """三维画布是否真的画出了内容；读不到画面时返回 None。"""
    surfaces = getattr(ctx.window, "active_surfaces", None)
    plotter = getattr(surfaces, "plotter", None) or getattr(ctx.window, "plotter", None)
    shot = getattr(plotter, "screenshot", None)
    if not callable(shot):
        return None
    try:
        image = np.asarray(shot(return_img=True))
    except Exception:
        return None
    if image.ndim < 2:
        return None
    flat = image.reshape(-1, image.shape[-1]) if image.ndim == 3 else image.reshape(-1, 1)
    colors = int(np.unique(flat[::7], axis=0).shape[0])
    try:
        # 窗口截图截不到嵌入的原生 OpenGL 窗口：三维画面单独从画布存一张。
        scene_path = ctx.args.output_dir / "initial_scene.png"
        shot(str(scene_path))
        ctx.frames.append({"name": "initial-scene", "scene": str(scene_path)})
    except Exception as exc:
        info("三维场景截图失败：" + str(exc))
    return colors > 16


def registry_bytes():
    path = Path(os.environ["BANDSCOPE_EXTENSION_ROOT"]) / "registry.json"
    try:
        return path.read_bytes()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# 场景
# ---------------------------------------------------------------------------


def stage_analysis(ctx):
    """① 积分分析：旧结果页保留、晚到信号只清理自己的记录、新任务正常完成。"""
    window, session = ctx.window, ctx.session
    plugin_record = session.manager.record(ANALYSIS_ID)
    old = plugin_record.instance

    spec = create_axis_slice(window, 0)
    ctx.slice_page_id = str(spec.page_id)
    if not focus_page(ctx, ctx.slice_page_id):
        return
    panels = ctx.panels.get(ANALYSIS_ID) or []
    if not panels:
        record("积分演示面板已挂载", False, "没有记录到面板")
        return
    old_panel = panels[-1]
    before = len(result_specs(window))
    old_panel.on_run()
    ok = pump_until(ctx, lambda: len(result_specs(window)) > before, 60.0)
    record("旧实例完成一次积分分析", ok, "结果页 " + str(len(result_specs(window))))
    if not ok:
        return
    first_spec = result_specs(window)[0]
    counts_before = card_counts(window, session)

    # 已完成但尚未投递的旧信号：工作线程已经结束，主线程还没有泵事件。
    bridge = session.host_for(ANALYSIS_ID)
    finished = threading.Event()

    def work(snapshot, params, cancel):
        try:
            return AnalysisCurve1D(
                x=np.asarray(snapshot.y, dtype=float),
                y=np.asarray(snapshot.data, dtype=float).sum(axis=0),
                title="旧任务",
            )
        finally:
            finished.set()

    handle = bridge.submit_analysis(bridge.capture_analysis_input(), work, title="旧任务")
    delivered = bool(finished.wait(10.0))
    deadline = time.perf_counter() + 10.0
    while time.perf_counter() < deadline and session._analysis_runner.owner_active(
        bridge.instance_token
    ):
        time.sleep(POLL_S)
    record(
        "旧任务已完成且信号尚未投递",
        handle is not None and delivered
        and not session._analysis_runner.owner_active(bridge.instance_token),
        "",
    )

    new = type(old)()
    releases = count_release(old)
    replacement = session.replace_instance(ANALYSIS_ID, new)
    record("积分分析替换完成", replacement.state == "completed", replacement.state + " " + replacement.message)
    record("旧实例恰好释放一次", releases() == 1, "release=" + str(releases()))
    record(
        "替换不切页",
        str(window.left_workspace.current_spec().page_id) == ctx.slice_page_id,
        str(window.left_workspace.current_spec().page_id),
    )
    counts_after = card_counts(window, session)
    record(
        "面板数量不变（一份）",
        counts_after["page_cards"][ANALYSIS_ID] == 1
        and counts_after["analysis"] == [ANALYSIS_ID]
        and counts_before["page_cards"] == counts_after["page_cards"],
        json.dumps(counts_after, ensure_ascii=False),
    )

    pump_until(ctx, lambda: session._snapshots == {}, 5.0)
    record(
        "晚到信号不建新结果页",
        len(result_specs(window)) == before + 1,
        "结果页 " + str(len(result_specs(window))),
    )
    record(
        "原有结果页仍在",
        window.left_workspace.page_by_id(first_spec.page_id) is not None,
        first_spec.page_id,
    )
    record(
        "旧句柄不能再提交",
        bridge.submit_analysis(bridge.capture_analysis_input(), work) is None,
        "",
    )

    new_panel = (ctx.panels.get(ANALYSIS_ID) or [])[-1]
    record("新实例挂出独立面板", new_panel is not old_panel, "")
    count_before = len(result_specs(window))
    new_panel.on_run()
    ok = pump_until(ctx, lambda: len(result_specs(window)) > count_before, 60.0)
    specs = result_specs(window)
    record(
        "新实例任务完成并登记到来源页",
        ok and specs[-1].source_page_id == ctx.slice_page_id,
        "结果页 " + str(len(specs)) + "，来源 " + str(getattr(specs[-1], "source_page_id", "")),
    )
    capture(ctx, "analysis-replaced")


def stage_timeout(ctx):
    """② 超时与重试：目标任务不响应取消时只报告仍在退出，任务结束后重试成功。"""
    window, session = ctx.window, ctx.session
    if not ctx.slice_page_id or not focus_page(ctx, ctx.slice_page_id):
        note_unexecuted("超时与重试", "没有可用的二维结果页")
        return
    plugin_record = session.manager.record(APPEARANCE_ID)
    old = plugin_record.instance
    bridge = session.host_for(APPEARANCE_ID)
    gate = threading.Event()
    started = threading.Event()

    def stubborn(snapshot, params, cancel):
        started.set()
        gate.wait(1.5)
        x = np.asarray(snapshot.x, dtype=float)
        return AnalysisCurve1D(x=x, y=np.zeros(x.size), title="不退出的任务")

    handle = bridge.submit_analysis(bridge.capture_analysis_input(), stubborn, title="不退出的任务")
    if handle is None or not started.wait(10.0):
        record("不响应取消的任务已提交", False, "handle=" + str(handle))
        return
    releases = count_release(old)
    new = type(old)()
    replacement = session.replace_instance(APPEARANCE_ID, new, timeout_ms=300)
    record("不响应取消时进入等待", replacement.state == "pending", replacement.state)
    timed_out = pump_until(ctx, lambda: replacement.state == "timeout", 5.0)
    kind, reason = session.plugin_lifecycle(APPEARANCE_ID)
    record(
        "超时只报告仍在退出",
        timed_out and kind == "exiting" and releases() == 0,
        kind + " / " + reason,
    )
    record(
        "旧入口已封口",
        bridge.submit_analysis(bridge.capture_analysis_input(), stubborn) is None,
        "",
    )
    record("新操作入口关闭", session.create_settings_panel(APPEARANCE_ID) is None, "")
    cleaned = pump_until(
        ctx, lambda: session.plugin_lifecycle(APPEARANCE_ID)[0] == "not_running", 10.0
    )
    counts = card_counts(window, session)
    record(
        "任务退出后旧实例安全收尾并释放一次",
        cleaned and releases() == 1 and counts["page_cards"][APPEARANCE_ID] == 0,
        "release=" + str(releases()) + " cards=" + json.dumps(counts["page_cards"], ensure_ascii=False),
    )
    retry = session.replace_instance(APPEARANCE_ID, new)
    counts = card_counts(window, session)
    record(
        "重试成功并挂回一份面板",
        retry.state == "completed" and counts["page_cards"][APPEARANCE_ID] == 1,
        retry.state + " cards=" + json.dumps(counts["page_cards"], ensure_ascii=False),
    )
    gate.set()
    capture(ctx, "timeout-retried")


def stage_migration(ctx):
    """③ 双视图迁移中替换：两端恢复、叠加层与定时器清理；第二个插件继续可用。"""
    window, session = ctx.window, ctx.session
    if not focus_page(ctx, ctx.home_page_id):
        return
    plugin_record = session.manager.record(SWARM_ID)
    old = plugin_record.instance
    finished = []
    original_finished = old.on_volume_migration_finished

    def on_finished(source, *, completed):
        finished.append((str(source.kind), bool(completed)))
        return original_finished(source, completed=completed)

    old.on_volume_migration_finished = on_finished
    releases = count_release(old)

    # 旧实例的设置窗口开着。
    old_settings_panel = session.create_settings_panel(SWARM_ID)
    old_dialog = None
    if old_settings_panel is not None:
        old_dialog = PluginSettingsDialog(
            None, session, SWARM_ID, panel=old_settings_panel, title="体素蜂群入场"
        )
        old_dialog.show()

    page_id = apply_selection(
        ctx, middle_bounds(ctx, 0.4), label="迁移中替换", settle=False
    )
    if not page_id:
        return
    if not wait_migration_started(ctx):
        record("迁移起播", False, "migration_active=False")
        render_settled(ctx)
        return
    pump_until(ctx, lambda: migration_progress(session) >= 0.3, 10.0)
    run = session._migration
    view_out, view_in = run.view_id_out, run.view_id_in
    timer = session._migration_timer
    active_before = active_view_id(window)
    surfaces = [window.view_surfaces(view) for view in (view_out, view_in)]
    observers_before = [observer_count(getattr(s, "plotter", None)) for s in surfaces]
    capture_scene(ctx, "migration-mid-out", view_out)
    capture_scene(ctx, "migration-mid-in", view_in)
    record(
        "替换发生在迁移播放中",
        bool(session.migration_active) and session._migration is run,
        "migration_active=" + str(bool(session.migration_active)),
    )

    new = type(old)()
    replacement = session.replace_instance(SWARM_ID, new)
    record("迁移中替换完成", replacement.state == "completed", replacement.state + " " + replacement.message)
    record("旧实例恰好释放一次", releases() == 1, "release=" + str(releases()))
    record(
        "迁移已收尾",
        session._migration is None and not bool(session.migration_active),
        "",
    )
    record("帧定时器已停", timer is not None and not timer.isActive(), "")
    restored = all(
        getattr(getattr(s, "volume_session", None), "_reveal", None) is None
        and not getattr(getattr(s, "intro_overlay", None), "active", False)
        for s in surfaces if s is not None
    )
    record("两端揭示通道与叠加层已清理", restored, "")
    visible = all(
        bool(s.volume_session.volume.GetVisibility())
        for s in surfaces
        if s is not None and getattr(s, "volume_session", None) is not None
    )
    record("两端真实体素可见", visible, "")
    observers_after = [observer_count(getattr(s, "plotter", None)) for s in surfaces]
    if any(value is None for value in observers_before + observers_after):
        note_unexecuted("两端交互观察者已移除", "读不到交互器的观察者集合")
    else:
        record(
            "两端交互观察者已移除",
            all(after < before for before, after in zip(observers_before, observers_after)),
            "替换前 " + str(observers_before) + " → 替换后 " + str(observers_after),
        )
    record(
        "旧实例收到成对收尾",
        sorted(finished) == [("migrate_in", False), ("migrate_out", False)],
        str(sorted(finished)),
    )
    if old_dialog is not None:
        record(
            "旧设置窗口已关闭",
            not old_dialog.isVisible() and old_dialog.panel() is None,
            "",
        )
    record("替换不切焦", active_view_id(window) == active_before, str(active_before))
    counts = card_counts(window, session)
    record(
        "第二个插件的面板仍在",
        counts["page_cards"][ANALYSIS_ID] == 1 and counts["page_cards"][APPEARANCE_ID] == 1,
        json.dumps(counts["page_cards"], ensure_ascii=False),
    )
    capture_scene(ctx, "migration-replaced-out", view_out)
    capture_scene(ctx, "migration-replaced-in", view_in)
    capture(ctx, "migration-replaced")

    # 第二个插件的任务继续可用（回到二维结果页跑一次）。
    if focus_page(ctx, ctx.slice_page_id):
        panels = ctx.panels.get(ANALYSIS_ID) or []
        if panels:
            count_before = len(result_specs(window))
            panels[-1].on_run()
            ok = pump_until(ctx, lambda: len(result_specs(window)) > count_before, 60.0)
            record("第二个插件的任务继续可用", ok, "结果页 " + str(len(result_specs(window))))

    # 新实例可以再迁移一次。
    if not focus_page(ctx, ctx.home_page_id):
        return
    page_id = apply_selection(
        ctx, middle_bounds(ctx, 0.3), label="新实例迁移", settle=False
    )
    if not page_id:
        return
    started = wait_migration_started(ctx)
    current = session._migration
    record(
        "新实例可以再次迁移",
        started and current is not None and current.instance is new,
        "migration_active=" + str(started),
    )
    second_views = (
        (current.view_id_out, current.view_id_in) if current is not None else (None, None)
    )
    stopped = pump_until(
        ctx, lambda: not bool(session.migration_active), MIGRATION_TIMEOUT_S
    )
    record("新实例的迁移正常收尾", stopped, "")
    capture_scene(ctx, "migration-new-out", second_views[0])
    capture_scene(ctx, "migration-new-in", second_views[1])
    capture(ctx, "migration-new-instance")


# ---------------------------------------------------------------------------
# 报告与入口
# ---------------------------------------------------------------------------


def write_report(ctx):
    payload = {
        "data": str(ctx.args.data),
        "host_version": APP_VERSION,
        "host_version_pinned": bool(ctx.pinned),
        "plugins": {pid: manifest_payload(pid) for pid in PLUGIN_IDS},
        "environment": {
            "qt_platform": os.environ.get("QT_QPA_PLATFORM"),
            "python": sys.version.split()[0],
            "platform": sys.platform,
        },
        "registry_unchanged": ctx.registry_before == ctx.registry_after,
        "executed": EXECUTED,
        "not_executed": NOT_EXECUTED,
        "manual_review": MANUAL_REVIEW,
        "results": RESULTS,
        "frames": ctx.frames,
    }
    (ctx.args.output_dir / "report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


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
        default=REPO_ROOT / ".local" / "outputs" / "plugin-instance-replacement",
    )
    args = parser.parse_args()
    if not args.data.is_file():
        parser.error("数据文件不存在：" + str(args.data))
    args.output_dir.mkdir(parents=True, exist_ok=True)

    pinned = pin_host_version_if_needed()
    archives = {pid: install_plugin(pid) for pid in PLUGIN_IDS}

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
    ctx = Context(args=args, app=app, pinned=pinned, archives=archives)
    install_mount_capture(ctx)
    window = refactored_app.My3DAnalyzer()
    window._save_splitter_sizes = lambda *a: None
    window.show()
    window._show_message = lambda title, text, *a, **k: info(
        "消息：" + str(title) + " / " + str(text)
    )
    ctx.window = window
    session = window.plugin_session
    ctx.session = session
    if session is None:
        record("主窗口创建插件会话", False, "plugin_session 为 None")
        write_report(ctx)
        window.close()
        return 1
    for pid in PLUGIN_IDS:
        plugin_record = session.manager.record(pid)
        ready = bool(
            plugin_record is not None
            and plugin_record.ready
            and plugin_record.instance is not None
        )
        record(
            "插件已加载 " + pid,
            ready,
            str(getattr(plugin_record, "version", "")) if ready else str(
                getattr(plugin_record, "load_error", "未安装")
            ),
        )
        if not ready:
            write_report(ctx)
            window.close()
            return 1

    window.load_data(str(args.data))
    if not render_settled(ctx):
        record("加载数据并渲染落定", False, "渲染超时")
    else:
        record("加载数据并渲染落定", True, "")
    spec = window.left_workspace.current_spec() or window.left_workspace.home_spec()
    ctx.home_page_id = str(getattr(spec, "page_id", "") or "")
    picture = volume_has_picture(ctx)
    if picture is None:
        note_unexecuted("三维视图有画面", "读不到三维画布的画面")
    else:
        record(
            "三维视图有画面",
            picture,
            ""
            if picture
            else "三维画布是空白：本次进程的三维 OpenGL 上下文不可用，三维相关项只核对了宿主状态",
        )
    capture(ctx, "initial")
    ctx.registry_before = registry_bytes()

    for name, stage in (
        ("① 积分分析替换", stage_analysis),
        ("② 超时与重试", stage_timeout),
        ("③ 双视图迁移中替换", stage_migration),
    ):
        try:
            stage(ctx)
        except Exception:
            record(name, False, traceback.format_exc())

    ctx.registry_after = registry_bytes()
    record("替换不写登记表", ctx.registry_before == ctx.registry_after, "")

    ctx.exit_code = 0 if all(item["ok"] for item in RESULTS) else 1
    write_report(ctx)
    window.close()
    return int(ctx.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
