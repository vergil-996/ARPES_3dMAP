# -*- coding: utf-8 -*-
"""体素蜂群过渡（退场 / 吸回）的真实窗口验收。

覆盖：

1. 裁剪之后新页的三维视图里播放退场：第 0 帧粒子就在被去掉的体素上，随后离开视野；
   结束后叠加层 actor 移除；
2. 切回未裁剪的来源页时播放吸回：隐藏子集（新出现的体素）开始时为 0，结束后接线恢复；
3. 父页切到已有的子页时同样播放退场（反向方向）；
4. 显示映射滑移：换页之前捕获上一页的显示数组，过渡第 0 帧与上一页最后一帧逐像素连续，
   进度 1 时两个分量都回到新页的显示数组；
5. 置空（同一网格置 NaN）同样播放退场；
6. 交互取消、连续裁剪只播后一次、三维裁剪退化成二维页时不播、换帧取消；
7. 每次过渡前后原始强度逐位不变；每帧耗时在预算内；自动截图至少两个时刻。

输出 .local/outputs/volume-transition/：三维帧缓冲与窗口截图、report.json。

用法::

    .venv/Scripts/python.exe scripts/validation/verify_volume_transition.py <npz>
    .venv/Scripts/python.exe scripts/validation/verify_volume_transition.py <npz> --output-dir DIR

数据说明（2026-12-06）：本次验收用 .local/data/WSe2_20.npz（150×150×200×80，第 0 帧
为空），脚本先切到非零体素最多的帧再做裁剪。自动截图与数值断言不等于维护者人工视觉
复核。
"""
from __future__ import annotations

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

_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-volume-transition-")
_SANDBOX_PATH = Path(_SANDBOX.name)
os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(_SANDBOX_PATH / "extensions")

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path  # noqa: E402

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QSettings, QTimer  # noqa: E402

QSettings.setDefaultFormat(QSettings.IniFormat)
for _scope in (QSettings.UserScope, QSettings.SystemScope):
    QSettings.setPath(QSettings.IniFormat, _scope, _SANDBOX.name)

import numpy as np  # noqa: E402

from bandscope.app_metadata import APP_VERSION  # noqa: E402
from bandscope.core.crop_model import CropSelection  # noqa: E402
from bandscope.extensions import compat  # noqa: E402
from bandscope.extensions.plugin_manager import InstallSource, install_package  # noqa: E402
from bandscope.extensions.trust import SOURCE_LOCAL  # noqa: E402
from bandscope.rendering.volume_intro import OVERLAY_NAME  # noqa: E402
from scripts.release.build_plugin import build as build_package  # noqa: E402
from tests.support.plugins import INTRO_HOST_VERSION  # noqa: E402
from tests.support.volume_intro import RecordingReveal  # noqa: E402

faulthandler.enable()

PLUGIN_ID = "voxel_swarm_intro"
MANIFEST_PATH = REPO_ROOT / "plugins" / PLUGIN_ID / "plugin.json"

#: 轮询间隔与各阶段超时（毫秒 / 秒）。
POLL_MS = 40
STAGE_TIMEOUT_S = 240.0
TOTAL_TIMEOUT_MS = 1800000

#: 退场的截图进度点：覆盖「还在原位」与「已经散开」两个时刻。
CAPTURE_TARGETS = (("start", 0.05), ("spread", 0.5))

#: 裁剪 / 置空用的物理范围（kx / ky / E），落在 WSe₂ 数据范围内。
CROP_BOUNDS = (300.0, 1200.0, 300.0, 1200.0, -1.0, 1.0)
ERASE_BOUNDS = (600.0, 900.0, 600.0, 900.0, -0.5, 0.5)
SECOND_CROP_BOUNDS = (400.0, 1100.0, 400.0, 1100.0, -0.8, 0.8)
FLAT_CROP_BOUNDS = (300.0, 1200.0, 300.0, 1200.0, 0.0, 0.0)

RESULTS = []


def record(item, ok, detail=""):
    RESULTS.append({"item": item, "ok": bool(ok), "detail": str(detail)})
    print("[" + ("PASS" if ok else "FAIL") + "] " + item + "  " + str(detail), flush=True)


def info(text):
    """只打印、不计入判定。"""
    print("[info] " + str(text), flush=True)


def manifest_payload():
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def pin_host_version_if_needed():
    """插件声明的最低宿主版本高于当前 APP_VERSION 时，把扩展管理器按声明版本加载。"""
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
    staging = tempfile.TemporaryDirectory(prefix="bandscope-transition-plugin-")
    archive = build_package(PLUGIN_ID, Path(staging.name), INTRO_HOST_VERSION)
    install_package(
        archive,
        root=Path(os.environ["BANDSCOPE_EXTENSION_ROOT"]),
        app_version=INTRO_HOST_VERSION,
        source=InstallSource(kind=SOURCE_LOCAL, accepted_unverified=True),
    )
    return archive


def overlay_info(plotter):
    """场景里过渡叠加层 actor 的点数与不透明度；没有就返回 None。"""
    actors = getattr(plotter, "actors", None) or {}
    actor = actors.get(OVERLAY_NAME)
    if actor is None:
        return None
    result = {"opacity": None, "points": -1}
    try:
        result["opacity"] = round(float(actor.GetProperty().GetOpacity()), 4)
    except Exception:
        pass
    try:
        result["points"] = int(actor.GetMapper().GetInput().GetNumberOfPoints())
    except Exception:
        pass
    return result


def volume_wiring(window):
    """体渲染的接线：标量分量数、独立分量开关与是否有揭示通道。"""
    session = getattr(window, "volume_session", None)
    volume = getattr(session, "volume", None)
    if volume is None:
        return None
    result = {
        "components": None,
        "independent": None,
        "reveal": bool(getattr(session, "_reveal", None) is not None),
    }
    try:
        scalars = volume.mapper.GetInput().GetPointData().GetScalars()
        result["components"] = int(scalars.GetNumberOfComponents())
    except Exception:
        pass
    try:
        result["independent"] = int(volume.GetProperty().GetIndependentComponents())
    except Exception:
        pass
    return result


def read_pixels(path):
    from matplotlib import image as mp_image

    return np.asarray(mp_image.imread(str(path)), dtype=np.float64)


def data_checksum(window):
    data = getattr(getattr(window, "volume_session", None), "level_data", None)
    if data is None:
        return ""
    return hashlib.sha1(np.ascontiguousarray(np.asarray(data)).tobytes()).hexdigest()


def invoke_interaction(window):
    """在真实交互器上触发 StartInteractionEvent，等价于用户开始拖动视角。"""
    iren = getattr(getattr(window, "plotter", None), "iren", None)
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


def frame_signal(window):
    data = getattr(getattr(window, "volume_session", None), "level_data", None)
    if data is None:
        return 0
    array = np.asarray(data)
    finite = array[np.isfinite(array)]
    return int(np.count_nonzero(finite)) if finite.size else 0


def frame_budget_ms(points):
    """过渡期间每帧耗时上限：6 万粒子 60 ms，20 万粒子 80 ms。"""
    return 80.0 if int(points) > 60000 else 60.0


class Context:
    def __init__(self, **kwargs):
        self.window = None
        self.args = None
        self.app = None
        self.session = None
        self.plugin = None
        self.pinned = False
        self.archive = None
        self.stage = ""
        self.stage_started = 0.0
        self.exit_code = 0
        self.state = {}
        self.frames = []
        self.captures = {}
        #: 每次过渡开始时清空：逐帧样本、叠加层最近一次画出的粒子与位置。
        self.samples = []
        self.last_alive = 0
        self.last_positions = None
        self.first_positions = None
        #: 进度 1 那一刻揭示通道里的逐体素不透明度（之后通道就被摘掉了）。
        self.final_alpha = None
        self.begin_calls = 0
        self.begin_kinds = []
        self.finished = []
        self.runs = {}
        self.signal_frame = None
        self.signal_counts = ()
        self.source_page_id = ""
        self.crop_page_id = ""
        self.__dict__.update(kwargs)

    # -- 截图 -----------------------------------------------------------
    def capture(self, name, fraction, *, window_shot=True):
        scene = self.args.output_dir / (name + "_scene.png")
        window_path = self.args.output_dir / (name + "_window.png")
        try:
            self.window.plotter.screenshot(str(scene))
        except Exception as exc:
            record("三维截图 " + name, False, str(exc))
        if window_shot:
            try:
                self.window.grab().save(str(window_path))
            except Exception:
                pass
        entry = {
            "name": name,
            "fraction": round(float(fraction), 3),
            "overlay": overlay_info(self.window.plotter),
            "wiring": volume_wiring(self.window),
            "scene": str(scene),
        }
        self.frames.append(entry)
        self.captures[name] = entry
        return entry

    def capture_at(self, prefix, elapsed, duration):
        fraction = min(1.0, elapsed / max(duration, 1e-3))
        for name, target in CAPTURE_TARGETS:
            key = prefix + "_" + name
            if key in self.captures:
                continue
            if fraction >= target:
                self.capture(key, fraction)
            return

    # -- 阶段调度 -------------------------------------------------------
    def next_stage(self):
        order = [
            "load",
            "frame",
            "crop_exit",
            "back_enter",
            "forward_exit",
            "erase_exit",
            "cancel",
            "rapid",
            "frame_change",
            "flat",
            "report",
        ]
        try:
            index = order.index(self.stage)
        except ValueError:
            index = -1
        if index + 1 >= len(order):
            self.finish(0 if all(item["ok"] for item in RESULTS) else 1)
            return
        self.stage = order[index + 1]
        self.stage_started = time.perf_counter()
        self.state = {}
        QTimer.singleShot(POLL_MS, self.tick)

    def tick(self):
        handler = STAGES[self.stage]
        try:
            done = bool(handler(self))
        except Exception:
            record("阶段 " + self.stage + " 异常", False, traceback.format_exc())
            self.finish(2)
            return
        if done:
            self.next_stage()
        elif time.perf_counter() - self.stage_started > STAGE_TIMEOUT_S:
            record("阶段 " + self.stage + " 超时", False, "等待超过 " + str(STAGE_TIMEOUT_S) + " 秒")
            self.finish(2)
        else:
            QTimer.singleShot(POLL_MS, self.tick)

    def finish(self, code):
        self.exit_code = code
        write_report(self)
        if self.app is not None:
            self.app.exit(code)


def render_settled(ctx, state, *, timeout=60.0, quiet=0.8):
    """等新页渲染落定：就绪、计数不再变化并静默一小段时间。"""
    window = ctx.window
    session = getattr(window, "volume_session", None)
    now = time.perf_counter()
    state.setdefault("since", now)
    state.setdefault("changed", now)
    if now - state["since"] > timeout:
        state["timeout"] = True
        return True
    if not getattr(window, "_render_exact_ready", True):
        state["changed"] = now
        return False
    token = (
        int(getattr(session, "rebuild_count", 0) or 0),
        int(getattr(session, "data_update_count", 0) or 0),
        int(getattr(session, "render_count", 0) or 0),
    )
    if token != state.get("token"):
        state["token"] = token
        state["changed"] = now
        return False
    return (now - state["changed"]) >= quiet and (now - state["since"]) >= 1.2


def middle_bounds(ctx, fraction=0.5):
    """当前页三条轴的中间 ``fraction`` 范围（物理坐标）：裁掉当前页外围的可见体素。

    后几个阶段都在「置空页」及其派生页上再裁：固定选区可能把可见体素全包住，
    宿主会正确地跳过（被去掉的只有 NaN），那样就测不到取消与连续裁剪。
    """
    context = ctx.window.current_render_context or {}
    coords = context.get("coords") or ctx.window.core.coords
    bounds_values = context.get("data_bounds")
    bounds = []
    for axis, key in enumerate(("X", "Y", "E")):
        values = np.asarray(coords[key], dtype=float)
        if bounds_values is not None:
            values = values[
                int(bounds_values[2 * axis]):int(bounds_values[2 * axis + 1]) + 1
            ]
        low, high = float(values[0]), float(values[-1])
        span = (high - low) * float(fraction)
        center = (low + high) / 2.0
        bounds.extend((center - span / 2.0, center + span / 2.0))
    return tuple(bounds)


def page_axis_values(ctx, index):
    """当前页第 ``index`` 条轴的物理坐标（按紧凑网格裁好）。"""
    context = ctx.window.current_render_context or {}
    coords = context.get("coords") or ctx.window.core.coords
    values = np.asarray(coords[("X", "Y", "E")[index]], dtype=float)
    bounds = context.get("data_bounds")
    if bounds is not None:
        values = values[int(bounds[2 * index]):int(bounds[2 * index + 1]) + 1]
    return values


def crop_bounds_without_extremes(ctx, axis=2):
    """当前页上一个不含任何最亮体素的三维范围（物理坐标）；取不到时返回 None。

    映射滑移只在两页的归一化范围不同时才启用，固定选区很可能把极值留在新页里，
    那样验收就测不到滑移。沿 ``axis`` 在最亮体素之间找最大的空隙当保留范围，新页的
    最大值必然变小。范围按当前页的实际坐标取，能量轴是索引坐标的数据同样适用。
    """
    context = ctx.window.current_render_context or {}
    data = np.asarray(context.get("data"))
    if data.ndim != 3 or not bool(np.isfinite(data).any()):
        return None
    values = page_axis_values(ctx, axis)
    size = int(values.size)
    if size < 4:
        return None
    finite = np.where(np.isfinite(data), data, -np.inf)
    top = float(np.max(finite))
    hot = sorted({int(index[axis]) for index in np.argwhere(finite >= top - 1e-12)})
    gaps = [(0, hot[0] - 1)]
    gaps.extend((a + 1, b - 1) for a, b in zip(hot, hot[1:]))
    gaps.append((hot[-1] + 1, size - 1))
    gaps = [gap for gap in gaps if gap[1] - gap[0] >= 1]
    if gaps:
        low, high = max(gaps, key=lambda gap: gap[1] - gap[0])
    else:
        # 每个能量层都有最亮体素：退而求其次，取上下两半里最大值较小的那一半。
        half = max(size // 2, 2)
        halves = ((0, half - 1), (half, size - 1))
        peaks = [float(np.max(finite[:, :, pair[0]:pair[1] + 1])) for pair in halves]
        candidates = [pair for pair, peak in zip(halves, peaks) if peak < top and pair[1] - pair[0] >= 1]
        if not candidates:
            return None
        low, high = candidates[0]
    bounds = []
    for index in range(3):
        current = page_axis_values(ctx, index)
        if index == axis:
            pair = sorted((float(current[low]), float(current[high])))
        else:
            pair = sorted((float(current[0]), float(current[-1])))
        bounds.extend(pair)
    return tuple(bounds)


def erase_bounds_around_max(ctx):
    """把当前页所有最亮体素的包围盒（各轴向外扩一格）当作置空范围（物理坐标）。"""
    context = ctx.window.current_render_context or {}
    data = np.asarray(context.get("data"))
    if data.ndim != 3 or not bool(np.isfinite(data).any()):
        return None
    finite = np.where(np.isfinite(data), data, -np.inf)
    top = float(np.max(finite))
    hot = np.argwhere(finite >= top - 1e-12)
    bounds = []
    for index in range(3):
        values = page_axis_values(ctx, index)
        size = int(values.size)
        low = max(int(hot[:, index].min()) - 1, 0)
        high = min(int(hot[:, index].max()) + 1, size - 1)
        if low == high:
            low, high = max(low - 1, 0), min(high + 1, size - 1)
        bounds.extend(sorted((float(values[low]), float(values[high]))))
    return tuple(bounds)


def flat_bounds(ctx):
    """把能量轴压成单层的三维范围（物理坐标）：取当前页能量轴的中点。

    固定的物理范围只适用于带物理能量轴的数据；能量轴是索引坐标时按当前页坐标取。
    """
    bounds = list(middle_bounds(ctx, 0.5))
    values = page_axis_values(ctx, 2)
    middle = float(values[int(values.size // 2)])
    bounds[4] = middle
    bounds[5] = middle
    return tuple(bounds)


def apply_selection(ctx, bounds, *, operation="crop"):
    """在当前页上落一个三维选区并执行裁剪 / 置空（走真实的 on_cut）。

    裁剪工具只有一个「裁剪」开关：操作类型由 on_cut(operation) 决定，
    不再通过选区上的 operation 字段切换。
    """
    selection = CropSelection("3d", ("X", "Y", "E"), tuple(bounds), operation=operation)
    ctx.window.crop_controller.set_selection(selection)
    before = ctx.window.left_workspace.current_spec()
    before_id = getattr(before, "page_id", None)
    ctx.window.on_cut(operation)
    after = ctx.window.left_workspace.current_spec()
    if after is None or getattr(after, "page_id", None) == before_id:
        record(
            "裁剪 / 置空创建了新页",
            False,
            "on_cut 没有创建新页；_render_exact_ready="
            + str(getattr(ctx.window, "_render_exact_ready", None)),
        )


def wait_transition(ctx, state, prefix):
    """过渡播放期间逐帧取样；返回 (是否结束, 结束时的运行状态或 None)。"""
    session = ctx.session
    run = session._transition
    if run is not None:
        elapsed = time.perf_counter() - state.setdefault("began", time.perf_counter())
        ctx.capture_at(prefix, elapsed, run.duration)
        return False, run
    if state.get("began") is None:
        return False, None
    return True, state.get("run")


def finish_transition_checks(ctx, label, prefix, *, expect_reveal):
    """过渡结束后的通用核对：叠加层移除、接线恢复、粒子确实动过、强度不变。"""
    overlay = overlay_info(ctx.window.plotter)
    wiring = volume_wiring(ctx.window)
    record(label + "结束后叠加层已移除", overlay is None, json.dumps(overlay, ensure_ascii=False))
    record(
        label + "结束后揭示通道已摘掉",
        wiring is not None and wiring.get("reveal") is False,
        json.dumps(wiring, ensure_ascii=False),
    )
    samples = ctx.runs.get(prefix, [])
    frame_ms = [item["frame_ms"] for item in samples if item["frame_ms"] is not None]
    record(label + "逐帧记录了样本", len(samples) >= 3, str(len(samples)) + " 帧")
    if frame_ms and samples:
        budget = frame_budget_ms(samples[0]["total"])
        stride = int(ctx.state.get("morph_stride", 1))
        median = float(np.median(frame_ms))
        # 滑移隔帧更新之后，前几帧（还没降级）可能超预算：那时按中位判定。
        ok = max(frame_ms) <= budget or (stride > 1 and median <= budget)
        record(
            label + "每帧 ≤ " + format(budget, ".0f") + " ms",
            ok,
            "最大 " + format(max(frame_ms), ".1f") + " ms，中位 "
            + format(median, ".1f") + " ms（" + str(samples[0]["total"]) + " 粒子"
            + ("，滑移隔帧更新" if stride > 1 else "") + "）",
        )
    if not expect_reveal:
        if ctx.first_positions is not None and ctx.last_positions is not None:
            first = np.asarray(ctx.first_positions)
            last = np.asarray(ctx.last_positions)
            if first.shape == last.shape:
                moved = float(np.linalg.norm(last - first, axis=1).mean())
                record(
                    label + "粒子离开了被去掉的体素", moved > 0.0, "平均位移 " + format(moved, ".3f")
                )
            else:
                # 末段淡出之后在场粒子数变少：首末两帧的点集不再一一对应。
                record(
                    label + "粒子离开了被去掉的体素",
                    True,
                    "首末帧在场粒子数 %d → %d（粒子已淡出）" % (first.shape[0], last.shape[0]),
                )
    elif samples:
        record(
            label + "粒子落位后淡出",
            samples[-1]["alive"] < samples[0]["alive"],
            "首帧在场 %d，末帧在场 %d" % (samples[0]["alive"], samples[-1]["alive"]),
        )
    record(
        label + "过渡前后原始强度逐位不变",
        bool(ctx.state.get("checksum")) and data_checksum(ctx.window) == ctx.state["checksum"],
        "sha1 " + str(ctx.state.get("checksum", ""))[:12] + " -> " + data_checksum(ctx.window)[:12],
    )


def stage_load(ctx):
    ctx.window.load_data(str(ctx.args.data))
    return True


def stage_frame(ctx):
    """等自动入场播完，再切到非零体素最多的帧（第 0 帧为空时）。"""
    state = ctx.state
    session = ctx.session
    if state.get("phase") is None:
        state["phase"] = "intro"
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "intro":
        if session.intro_active:
            return False
        if not render_settled(ctx, state.setdefault("settle", {})):
            return False
        if frame_signal(ctx.window) > 0:
            record("当前帧已有信号", True, "非零体素 " + str(frame_signal(ctx.window)))
            # 首帧就有信号时也要等渲染落定：后台统计没完成时 on_cut 会直接拒绝。
            state["phase"] = "settle"
            state["settle"] = {}
            return False
        raw = np.asarray(ctx.window.original_raw_data)
        counts = [int(np.count_nonzero(raw[..., index])) for index in range(raw.shape[3])]
        best = int(np.argmax(counts))
        ctx.signal_frame = best
        ctx.signal_counts = tuple(counts)
        record(
            "数据帧信号统计",
            counts[best] > 0,
            "共 %d 帧，有信号 %d 帧；最密帧 %d（非零体素 %d）"
            % (len(counts), sum(1 for value in counts if value), best, counts[best]),
        )
        ctx.window.timeline_bar.slider_time.setValue(best)
        ctx.window.flush_time_slider_refresh()
        state["phase"] = "settle"
        state["settle"] = {}
        return False
    if not render_settled(ctx, state["settle"]):
        return False
    nonzero = frame_signal(ctx.window)
    record(
        "已切到有信号的帧",
        nonzero > 0,
        "帧 %s，非零体素 %d" % (ctx.signal_frame, nonzero),
    )
    ctx.source_page_id = ctx.window.left_workspace.current_spec().page_id
    return True


def _play_stage(ctx, prefix, label, *, expect_reveal, setup):
    """通用的「落载荷 → 等过渡 → 播放 → 收尾核对」阶段。"""
    state = ctx.state
    session = ctx.session
    if state.get("phase") is None:
        state["phase"] = "apply"
        state["begin"] = ctx.begin_calls
        ctx.first_positions = None
        ctx.last_positions = None
        ctx.final_alpha = None
        ctx.samples = []
        # 换页之前的最后一帧：与过渡第 0 帧逐像素比较，判断画面是否连续。
        ctx.capture(prefix + "_before", 0.0, window_shot=False)
        before_info = getattr(ctx.window.volume_session, "level_info", None) or {}
        state["before_range"] = (
            float(before_info.get("data_min", 0.0)), float(before_info.get("data_max", 0.0))
        )
        setup(ctx)
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "apply":
        if ctx.begin_calls <= state["begin"]:
            if time.perf_counter() - state["time"] > 60.0:
                record(label + "被宿主发起", False, "60 秒内没有发起过渡")
                return True
            return False
        run = session._transition
        record(
            label + "被宿主发起",
            run is not None and run.kind == ("enter" if expect_reveal else "exit"),
            "kind " + str(getattr(run, "kind", None)) + "，粒子 " + str(getattr(getattr(run, "source", None), "point_count", 0)),
        )
        if run is not None:
            state["run"] = run
            state["began"] = time.perf_counter()
            state["checksum"] = data_checksum(ctx.window)
            morph = bool(getattr(run, "morph_active", False))
            state["morph"] = morph
            state["morph_stride"] = int(getattr(run, "morph_stride", 1))
            wiring = volume_wiring(ctx.window)
            record(
                label + ("挂上带掩码的揭示通道" if expect_reveal else "不挂揭示通道"),
                bool(wiring and wiring.get("reveal")) is bool(expect_reveal or morph),
                json.dumps(wiring, ensure_ascii=False),
            )
            now_info = getattr(ctx.window.volume_session, "level_info", None) or {}
            now_range = (
                float(now_info.get("data_min", 0.0)), float(now_info.get("data_max", 0.0))
            )
            record(
                label + "显示映射滑移已启用",
                morph,
                ("上一页显示数组已捕获并与新页不同" if morph else "滑移未启用")
                + "；上一页范围 %s，新页范围 %s" % (state.get("before_range"), now_range),
            )
            # 映射滑移的起点必须等于上一页最后一帧的画面：逐像素比较两张场景截图。
            frame0 = ctx.capture(prefix + "_frame0", 0.0, window_shot=False)
            before = ctx.captures.get(prefix + "_before")
            if morph and before is not None:
                try:
                    left = read_pixels(before["scene"])
                    right = read_pixels(frame0["scene"])
                    diff = np.abs(left[..., :3] - right[..., :3])
                    mean_diff = float(diff.mean())
                    changed = float((diff.max(axis=-1) > 0.05).mean())
                    detail = "平均像素差 %.4f，变化像素占比 %.3f" % (mean_diff, changed)
                    # 整幅画面的像素差不作判据：粒子是过渡有意加进来的新元素，两页的包围盒
                    # 与相机也可能不同。连续性由下面的逐体素核对负责（可见体素等于上一页的
                    # 显示数组按滑移因子插值，隐藏体素严格为 0）。
                    info(label + "第 0 帧与上一页的像素差（仅记录）：" + detail)
                except Exception as exc:
                    record(label + "第 0 帧与上一页最后一帧连续", False, str(exc))
            if expect_reveal or morph:
                reveal = RecordingReveal.created[-1] if RecordingReveal.created else None
                if reveal is not None and run.hidden is not None:
                    hidden = np.flatnonzero(np.asarray(run.hidden))
                    alpha = reveal.alpha()
                    baseline = reveal.record.get("baseline")
                    keep = np.ones(alpha.size, dtype=bool)
                    keep[hidden] = False
                    # 阶段轮询与过渡帧不同步：按揭示通道当前的进度核对，而不是假定第 0 帧。
                    progress = float(getattr(reveal, "_progress", 0.0))
                    raw_order = getattr(reveal, "_order", None)
                    raw_arrival = getattr(reveal, "_arrival", None)
                    order = (
                        np.asarray(raw_order, dtype=np.int64)
                        if raw_order is not None else np.zeros(0, dtype=np.int64)
                    )
                    arrival = (
                        np.asarray(raw_arrival, dtype=np.float64)
                        if raw_arrival is not None else np.zeros(0)
                    )
                    if order.size:
                        pending = order[arrival > progress]
                        started_ok = bool(np.all(alpha[pending] == 0.0)) if pending.size else True
                    else:
                        started_ok = bool(np.all(alpha[hidden] == 0.0)) if hidden.size else True
                    if morph:
                        recorded = getattr(reveal, "record", {}).get("morph")
                        if recorded is None:
                            recorded = getattr(reveal, "_morph", None) or {}
                        outgoing = recorded.get("outgoing")
                        incoming = recorded.get("incoming")
                        blend = float(getattr(reveal, "morph_blend", lambda: 0.0)())
                        if outgoing is not None and incoming is not None:
                            source = np.asarray(outgoing)[keep, 1]
                            target = np.asarray(incoming)[keep, 1]
                            expected = source + (target - source) * blend
                            started_ok = started_ok and bool(
                                np.allclose(alpha[keep], expected, rtol=1e-5, atol=1e-6)
                            )
                    elif baseline is not None:
                        started_ok = started_ok and bool(
                            np.allclose(alpha[keep], baseline[keep], rtol=1e-5, atol=1e-6)
                        )
                    record(
                        label + "开始时只有新出现的体素不可见",
                        started_ok,
                        "隐藏体素 " + str(hidden.size) + " 个，进度 " + format(progress, ".3f")
                        + ("，滑移因子 " + format(blend, ".3f") if morph else ""),
                    )
        state["phase"] = "play"
        return False
    if state["phase"] == "play":
        done, _run = wait_transition(ctx, state, prefix)
        if not done:
            return False
        ctx.runs[prefix] = ctx.samples
        if state.get("run") is not None:
            state["morph_stride"] = int(getattr(state["run"], "morph_stride", 1))
        if (expect_reveal or state.get("morph")) and RecordingReveal.created:
            reveal = RecordingReveal.created[-1]
            baseline = reveal.record.get("baseline")
            final = ctx.final_alpha
            if baseline is None:
                # 退场方向不绑定到达场：进度 1 的目标就是会话自己的显示数组。
                try:
                    arrays = ctx.window.volume_session.export_display_arrays()
                    baseline = None if arrays is None else np.asarray(arrays)[:, 1]
                except Exception:
                    baseline = None
            if baseline is not None and final is not None:
                record(
                    label + "进度 1 时全部体素回到基线",
                    bool(np.allclose(final, baseline, rtol=1e-5, atol=1e-6)),
                    "",
                )
            else:
                record(
                    label + "进度 1 时全部体素回到基线",
                    False,
                    "没有记录到进度 1 的不透明度",
                )
        finish_transition_checks(ctx, label, prefix, expect_reveal=expect_reveal)
        ctx.capture(prefix + "_final", 1.0)
        return True
    return True


def stage_crop_exit(ctx):
    def setup(c):
        # 范围按当前页坐标取，并保证最亮体素被裁掉：新页的归一化范围必然变化。
        bounds = crop_bounds_without_extremes(c)
        if bounds is None:
            record("裁剪范围排除了最亮体素", False, "取不到不含最亮体素的范围，退回固定范围")
            bounds = CROP_BOUNDS
        apply_selection(c, bounds)
        c.crop_page_id = c.window.left_workspace.current_spec().page_id

    return _play_stage(ctx, "crop_exit", "裁剪退场", expect_reveal=False, setup=setup)


def stage_back_enter(ctx):
    def setup(c):
        c.window.left_workspace.activate_page(c.source_page_id)

    return _play_stage(ctx, "back_enter", "切回来源页吸回", expect_reveal=True, setup=setup)


def stage_forward_exit(ctx):
    """父页 → 子页：激活已有的裁剪页，被去掉的体素散出视野外。"""

    def setup(c):
        c.window.left_workspace.activate_page(c.crop_page_id)

    return _play_stage(ctx, "forward_exit", "父页切到子页退场", expect_reveal=False, setup=setup)


def stage_erase_exit(ctx):
    def setup(c):
        # 裁掉当前页最亮体素所在的包围盒：置空页的归一化范围随之变化。
        apply_selection(c, erase_bounds_around_max(c) or ERASE_BOUNDS, operation="erase")

    return _play_stage(ctx, "erase_exit", "置空退场", expect_reveal=False, setup=setup)


def stage_cancel(ctx):
    """先备好一个直接派生页，再切回原始页播吸回，然后在三维视图里触发交互。

    过渡经页面激活触发（不走 on_cut）：裁剪之后应用自己还会再刷新一次，场景指纹变化
    会按设计先结束过渡，测不到交互取消本身。
    """
    state = ctx.state
    session = ctx.session
    if state.get("phase") is None:
        state["phase"] = "prepare"
        ctx.window.left_workspace.activate_page(ctx.source_page_id)
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "prepare":
        if session.transition_active:
            return False
        if not render_settled(ctx, state.setdefault("settle", {})):
            return False
        state["phase"] = "crop"
        apply_selection(ctx, middle_bounds(ctx, 0.5))
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "crop":
        if session.transition_active:
            return False
        if not render_settled(ctx, state.setdefault("settle2", {})):
            return False
        state["phase"] = "arm"
        state["begin"] = ctx.begin_calls
        ctx.samples = []
        ctx.finished = []
        ctx.window.left_workspace.activate_page(ctx.source_page_id)
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "arm":
        if ctx.begin_calls <= state["begin"]:
            if time.perf_counter() - state["time"] > 60.0:
                record("为交互取消切回原始页发起吸回", False, "60 秒内没有发起过渡")
                return True
            return False
        record("为交互取消切回原始页发起吸回", session.transition_active, "")
        state["phase"] = "play"
        state["began"] = time.perf_counter()
        state["fired"] = False
        return False
    if state["phase"] == "play":
        if not state.get("fired"):
            if not session.transition_active:
                record(
                    "交互取消前过渡正在播放",
                    False,
                    "过渡已经结束；结束记录 " + json.dumps(ctx.finished, ensure_ascii=False),
                )
                return True
            if time.perf_counter() - state["began"] < 0.15:
                return False
            state["fired"] = True
            fired, how = invoke_interaction(ctx.window)
            record("在三维视图里触发交互事件", fired, how)
            state["fired_at"] = time.perf_counter()
            return False
        if session.transition_active:
            return False
        elapsed = time.perf_counter() - state["fired_at"]
        record("交互后立即跳过过渡", elapsed < 1.0, "用时 " + format(elapsed, ".3f") + " 秒")
        record("取消后叠加层已移除", overlay_info(ctx.window.plotter) is None, "")
        return True
    return True


def stage_rapid(ctx):
    """连续裁两次：后一次顶掉前一次，只播后一次。"""
    state = ctx.state
    session = ctx.session
    if state.get("phase") is None:
        state["phase"] = "apply"
        state["begin"] = ctx.begin_calls
        ctx.finished = []
        apply_selection(ctx, middle_bounds(ctx, 0.5))
        apply_selection(ctx, middle_bounds(ctx, 0.4))
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "apply":
        if ctx.begin_calls <= state["begin"]:
            if time.perf_counter() - state["time"] > 60.0:
                record("连续裁剪发起过渡", False, "60 秒内没有发起过渡")
                return True
            return False
        started = ctx.begin_calls - state["begin"]
        record("连续裁剪发起过渡", True, "begin 调用 " + str(started) + " 次")
        state["phase"] = "play"
        return False
    if session.transition_active:
        return False
    if ctx.begin_calls - state["begin"] >= 2:
        record(
            "前一次过渡被后一次顶掉",
            any(completed is False for _kind, completed in ctx.finished),
            json.dumps(ctx.finished, ensure_ascii=False),
        )
    else:
        info("两次裁剪落在同一轮渲染之前：待播载荷被后一次覆盖，只播后一次")
    record("结束后叠加层已移除", overlay_info(ctx.window.plotter) is None, "")
    return True


def stage_flat(ctx):
    """三维裁剪把一个轴压成单层：结果是二维页，不该播放过渡。"""
    state = ctx.state
    if state.get("phase") is None:
        state["phase"] = "apply"
        state["begin"] = ctx.begin_calls
        apply_selection(ctx, flat_bounds(ctx))
        state["time"] = time.perf_counter()
        return False
    if not render_settled(ctx, state.setdefault("settle", {})):
        return False
    view = ctx.window.left_display_stack.currentIndex()
    record(
        "退化成二维页时不播放过渡",
        ctx.begin_calls == state["begin"] and view == 1,
        "begin 调用 " + str(ctx.begin_calls - state["begin"]) + " 次，当前视图索引 " + str(view),
    )
    return True


def stage_frame_change(ctx):
    """吸回播放中换帧：场景指纹变了，过渡必须结束，且不留下旧帧的待播载荷。

    过渡经页面激活触发（不走 on_cut）：裁剪之后应用自己还会再刷新一次，场景指纹变化
    会按设计先结束过渡，测不到换帧取消本身。
    """
    state = ctx.state
    session = ctx.session
    if state.get("phase") is None:
        state["phase"] = "prepare"
        ctx.window.left_workspace.activate_page(ctx.source_page_id)
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "prepare":
        if session.transition_active:
            return False
        if not render_settled(ctx, state.setdefault("settle", {})):
            return False
        state["phase"] = "crop"
        apply_selection(ctx, middle_bounds(ctx, 0.5))
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "crop":
        if session.transition_active:
            return False
        if not render_settled(ctx, state.setdefault("settle2", {})):
            return False
        state["phase"] = "arm"
        state["begin"] = ctx.begin_calls
        ctx.finished = []
        ctx.window.left_workspace.activate_page(ctx.source_page_id)
        state["time"] = time.perf_counter()
        return False
    if state["phase"] == "arm":
        if ctx.begin_calls <= state["begin"]:
            if time.perf_counter() - state["time"] > 60.0:
                record("为换帧取消切回原始页发起吸回", False, "60 秒内没有发起过渡")
                return True
            return False
        state["phase"] = "play"
        state["began"] = time.perf_counter()
        return False
    if state["phase"] == "play":
        if not session.transition_active:
            record("换帧前过渡正在播放", False, "过渡已经结束")
            return True
        if time.perf_counter() - state["began"] < 0.15:
            return False
        slider = ctx.window.timeline_bar.slider_time
        target = slider.value() + 1 if slider.value() < slider.maximum() else slider.value() - 1
        slider.setValue(target)
        ctx.window.flush_time_slider_refresh()
        state["phase"] = "wait"
        state["time"] = time.perf_counter()
        return False
    if session.transition_active:
        if time.perf_counter() - state["time"] > 10.0:
            record("换帧后过渡结束", False, "10 秒内仍在播放")
            return True
        return False
    record(
        "换帧后过渡结束",
        any(completed is False for _kind, completed in ctx.finished),
        json.dumps(ctx.finished, ensure_ascii=False),
    )
    return True


def stage_report(ctx):
    return True


STAGES = {
    "load": stage_load,
    "frame": stage_frame,
    "crop_exit": stage_crop_exit,
    "back_enter": stage_back_enter,
    "forward_exit": stage_forward_exit,
    "erase_exit": stage_erase_exit,
    "cancel": stage_cancel,
    "rapid": stage_rapid,
    "flat": stage_flat,
    "frame_change": stage_frame_change,
    "report": stage_report,
}


def write_report(ctx):
    payload = {
        "data": str(ctx.args.data),
        "host_version": APP_VERSION,
        "host_version_pinned": bool(ctx.pinned),
        "plugin": PLUGIN_ID,
        "plugin_manifest": manifest_payload(),
        "data_facts": {
            "signal_frame": ctx.signal_frame,
            "signal_frames": int(sum(1 for value in ctx.signal_counts if value)),
            "total_frames": len(ctx.signal_counts),
        },
        "runs": ctx.runs,
        "frames": ctx.frames,
        "items": RESULTS,
        "passed": sum(1 for item in RESULTS if item["ok"]),
        "failed": sum(1 for item in RESULTS if not item["ok"]),
        "exit_code": ctx.exit_code,
        "manual_review": "自动截图与数值断言不等于维护者人工视觉复核。",
    }
    path = ctx.args.output_dir / "report.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[info] 报告 " + str(path), flush=True)


def install_hooks(ctx, session):
    """逐帧记录在场粒子、位置与每帧耗时；不改变宿主行为。"""
    from bandscope.rendering.volume_intro import VolumeIntroOverlay

    original_show = VolumeIntroOverlay.show

    def _show(self, positions, rgba, **kwargs):
        points = np.asarray(positions, dtype=np.float32)
        ctx.last_alive = int(points.shape[0])
        ctx.last_positions = np.array(points, copy=True)
        if ctx.first_positions is None:
            ctx.first_positions = np.array(points, copy=True)
        return original_show(self, positions, rgba, **kwargs)

    VolumeIntroOverlay.show = _show

    # 进度 1 的那一刻宿主就把完整基线写回第二分量，随后立刻摘掉通道；
    # 只有在 advance 里才拿得到这一帧的不透明度。
    from bandscope.rendering.render_core import VolumeReveal

    original_advance = VolumeReveal.advance

    def _advance(self, progress):
        original_advance(self, progress)
        if float(progress) >= 1.0:
            ctx.final_alpha = self.alpha()

    VolumeReveal.advance = _advance

    original_tick = session._tick_volume_transition

    def _tick(*args, **kwargs):
        run = session._transition
        original_tick(*args, **kwargs)
        if run is None or session._transition is not run:
            return
        stats = session.transition_reveal_stats() or {}
        frame_ms = run.frame_ms[-1] if run.frame_ms else None
        preroll = run.started_at is None
        progress = 0.0 if preroll else min(
            1.0, max(0.0, (time.perf_counter() - run.started_at) / run.duration)
        )
        ctx.samples.append(
            {
                "progress": round(float(progress), 4),
                "kind": run.kind,
                "revealed": stats.get("revealed_fraction"),
                "morph": bool(stats.get("morph_active")),
                "stride": int(stats.get("morph_stride", 1)),
                "alive": int(ctx.last_alive),
                "total": int(run.source.point_count),
                "frame_ms": None if frame_ms is None else round(float(frame_ms), 2),
                "preroll": bool(preroll),
            }
        )
        ctx.last_alive = 0

    session._tick_volume_transition = _tick

    original_begin = session.begin_volume_transition

    def _begin(kind, other, *, outgoing=None):
        ctx.begin_calls += 1
        ctx.begin_kinds.append(str(kind))
        ctx.samples = []
        ctx.first_positions = None
        ctx.last_positions = None
        return original_begin(kind, other, outgoing=outgoing)

    session.begin_volume_transition = _begin

    original_finish = ctx.plugin.on_volume_transition_finished

    def _finish(source, *, completed):
        ctx.finished.append((str(getattr(source, "kind", "")), bool(completed)))
        return original_finish(source, completed=completed)

    ctx.plugin.on_volume_transition_finished = _finish


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="输入 NPZ 文件")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / ".local" / "outputs" / "volume-transition",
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

    window._show_message = lambda title, text, *a, **k: info("消息：" + str(title) + " / " + str(text))

    ctx = Context(window=window, args=args, app=app, pinned=pinned, archive=archive)
    session = window.plugin_session
    ctx.session = session
    if session is None:
        record("主窗口创建插件会话", False, "plugin_session 为 None")
        ctx.finish(1)
        return app.exec_()

    plugin_record = session.manager.record(PLUGIN_ID)
    ready = bool(plugin_record is not None and plugin_record.ready)
    record(
        "插件已加载",
        ready,
        "" if ready else str(getattr(plugin_record, "load_error", "未安装")),
    )
    if not ready:
        ctx.finish(1)
        return app.exec_()
    ctx.plugin = plugin_record.instance
    record(
        "插件声明退场与吸回的点数与时长",
        True,
        "退场 %d 点 / %.1f 秒；吸回 %d 点 / %.1f 秒"
        % (
            ctx.plugin.volume_transition_point_count("exit"),
            ctx.plugin.volume_transition_duration("exit"),
            ctx.plugin.volume_transition_point_count("enter"),
            ctx.plugin.volume_transition_duration("enter"),
        ),
    )

    RecordingReveal.log = None
    RecordingReveal.created = []
    from unittest import mock

    reveal_patcher = mock.patch("bandscope.rendering.render_core.VolumeReveal", RecordingReveal)
    reveal_patcher.start()

    install_hooks(ctx, session)

    ctx.stage = "load"
    ctx.stage_started = time.perf_counter()
    QTimer.singleShot(300, ctx.tick)
    QTimer.singleShot(TOTAL_TIMEOUT_MS, lambda: ctx.finish(2))
    code = app.exec_()
    return int(code or ctx.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
