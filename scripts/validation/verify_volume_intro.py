# -*- coding: utf-8 -*-
"""体素蜂群入场插件（API 5）的真实窗口验收。

覆盖：

1. 加载真实 NPZ 后，主窗口在第一次三维渲染之后自动播放入场叠加层；
2. 播放期间真实体素由逐体素揭示通道接管（二分量、不隐藏体积 actor）：每帧记录
   已点亮体素比例、在场粒子数与每帧耗时；揭示与粒子淡出同步（差值 ≤ 10 个百分点）；
3. 揭示窗口内画面亮度单调收敛到终值，没有单帧突变（单步 ≤ 0.30 × 终值）；
4. 结束后揭示通道摘掉、不透明度回到基准：接线恢复，重新渲染后画面逐像素一致；
5. 整段入场前后原始强度数组逐位不变；
6. 插件管理「已安装」列表里本插件条目末尾的「设置」入口：参数面板包含总开关、六个
   滑块与「恢复默认」，三维视图「外观」页的卡片只剩「重播入场效果」；对话框里的改动
   立即对下一次入场生效，「保存为新建默认值」写入本机设置，关闭对话框时未保存的改动
   丢弃，重新打开时显示已保存的值；面板完整落在对话框视口内，右侧数值不被裁切；
7. 设置入口里保存的参数（时长、粒子数）经协议声明影响宿主抽样与帧循环；入场期间
   每帧耗时不超过预算（6 万粒子 60 ms，20 万粒子 80 ms）。自动入场与重播要截图，
   截图会挤占动画时间，所以耗时在两个不截图的专用阶段（perf60、perf200）里量；
8. 重播可以对当前数据体再播一次（真实点击外观页卡片的「重播入场效果」）；
9. 三维视图里一交互就立即跳过动画；
10. 自动入场第一帧之前不出现完整数据体：新体数据接进管线到入场启动结束之间宿主
    不出图，入场开始前的帧缓冲也不是完整画面；
11. 第 0 帧没有信号时切到非零体素最多的那一帧，并在这一帧上重放「加载路径」的入场
    （重放待播标志 + 数据源刷新），逐像素核对入场开始前的帧缓冲不是完整数据体；
12. 入场与 NaN 掩码网格、裁剪平面、色带锁定、局部增强分别同时使用，以及四项同时使用：
    每种状态下入场都能播放、揭示通道接管、结束后接线与画面回到正常渲染；
13. 每种状态下的入场前后原始强度逐位不变。

输出 .local/outputs/volume-intro/：三维帧缓冲与窗口截图、设置对话框与插件管理页截图、
report.json。

用法::

    .venv/Scripts/python.exe scripts/validation/verify_volume_intro.py <npz>
    .venv/Scripts/python.exe scripts/validation/verify_volume_intro.py <npz> --output-dir DIR

说明：插件清单声明的最低宿主版本高于当前 APP_VERSION 时，本脚本把宿主扩展管理器
按声明版本加载，并在报告里记下 host_version_pinned；宿主版本已满足声明时不做替换，
报告里记为 false。自动截图与数值断言不等于维护者人工视觉复核。

数据说明（2026-12-06）：本次验收用 .local/data/WSe2_20.npz（sample 150×150×200×80，
Fortran 序，kx/ky 0–1500、E −2–2、time 0–18）。它与计划里写的 WSe2_step.npz
（150×150×200×25）不是同一份：80 帧里只有 34 帧有稀疏信号，第 0 帧全 0。脚本因此
在加载后自动切到非零体素最多的帧，并把该帧与逐帧统计写进 report.json；依赖画面内容
的判定（揭示同步、亮度收敛、入场前闪屏）都在这一帧上做，自动入场（第 0 帧）只判定
与数据无关的项。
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

_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-volume-intro-")
_SANDBOX_PATH = Path(_SANDBOX.name)
os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(_SANDBOX_PATH / "extensions")

from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QSettings, QTimer

QSettings.setDefaultFormat(QSettings.IniFormat)
for _scope in (QSettings.UserScope, QSettings.SystemScope):
    QSettings.setPath(QSettings.IniFormat, _scope, _SANDBOX.name)

import numpy as np  # noqa: E402

from bandscope.app_metadata import APP_VERSION  # noqa: E402
from bandscope.extensions import compat  # noqa: E402
from bandscope.extensions.plugin_manager import (  # noqa: E402
    InstallSource,
    install_package,
)
from bandscope.extensions.trust import SOURCE_LOCAL  # noqa: E402
from bandscope.rendering.volume_intro import OVERLAY_NAME  # noqa: E402
from plugins.voxel_swarm_intro.swarm import REVEAL_START  # noqa: E402
from scripts.release.build_plugin import build as build_package  # noqa: E402
from tests.support.plugins import INTRO_HOST_VERSION  # noqa: E402

faulthandler.enable()

PLUGIN_ID = "voxel_swarm_intro"
MANIFEST_PATH = REPO_ROOT / "plugins" / PLUGIN_ID / "plugin.json"

#: 轮询间隔与各阶段超时（毫秒）。
POLL_MS = 40
STAGE_TIMEOUT_S = 240.0
TOTAL_TIMEOUT_MS = 1800000

#: 揭示验收阈值（计划里的真实窗口验收项）。
SYNC_TOLERANCE = 0.10
STEP_TOLERANCE = 0.30
MONOTONE_TOLERANCE = 0.02
CONVERGE_TOLERANCE = 0.05
RERENDER_WAIT_S = 0.8
#: 入场开始前的帧缓冲与入场结束后完整画面的差异像素占比：低于它说明闪过完整数据体。
PRE_INTRO_PIXEL_TOLERANCE = 0.001

#: 自动入场与重播的截图进度点：覆盖飞行段与整个揭示窗口。
CAPTURE_TARGETS = (
    ("early", 0.10),
    ("flight", 0.35),
    ("reveal_a", 0.57),
    ("reveal_b", 0.63),
    ("reveal_c", 0.69),
    ("reveal_d", 0.75),
    ("reveal_e", 0.81),
    ("reveal_f", 0.87),
    ("reveal_g", 0.93),
    ("reveal_h", 0.98),
)
#: 这些截图同时保存整个窗口（其余只存三维帧缓冲）。
WINDOW_SHOTS = ("early", "reveal_d", "final")

#: 重播阶段使用的参数：在设置入口阶段经对话框设置并保存为默认值。
REPLAY_DURATION = 4.0
REPLAY_POINTS = 200000
REPLAY_SPREAD = 1.9

#: 组合验收（NaN 掩码 / 裁剪平面 / 色带锁定 / 局部增强）用的参数与截图进度点。
COMBO_PARAMS = {
    "enabled": True,
    "duration": 2.2,
    "points": 60000,
    "magnet": 2.4,
    "swirl": 0.6,
    "spread": 1.7,
    "size": 1.0,
}
COMBO_TARGETS = (
    ("early", 0.10),
    ("flight", 0.35),
    ("reveal_a", 0.57),
    ("reveal_c", 0.69),
    ("reveal_e", 0.81),
    ("reveal_g", 0.93),
    ("reveal_h", 0.98),
)
#: 换帧或改状态之后等渲染落定：静默时间、最短等待与上限（秒）。
SETTLE_QUIET_S = 0.8
SETTLE_MIN_S = 1.2
SETTLE_TIMEOUT_S = 45.0

RESULTS = []


def record(item, ok, detail=""):
    RESULTS.append({"item": item, "ok": bool(ok), "detail": str(detail)})
    print("[" + ("PASS" if ok else "FAIL") + "] " + item + "  " + str(detail), flush=True)


def info(text):
    """只打印、不计入判定：截图干扰下的耗时这类仅供参考的数字。"""
    print("[info] " + str(text), flush=True)


def frame_budget_ms(points):
    """入场期间每帧耗时上限：6 万粒子 60 ms，20 万粒子 80 ms。"""
    return 80.0 if int(points) > 60000 else 60.0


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
        "[info] 宿主 "
        + APP_VERSION
        + " 不满足插件声明 "
        + str(payload.get("requires_app"))
        + "；本次按 "
        + INTRO_HOST_VERSION
        + " 加载扩展管理器（开发期验收）",
        flush=True,
    )
    return True


def install_plugin():
    staging = tempfile.TemporaryDirectory(prefix="bandscope-intro-plugin-")
    archive = build_package(PLUGIN_ID, Path(staging.name), INTRO_HOST_VERSION)
    install_package(
        archive,
        root=Path(os.environ["BANDSCOPE_EXTENSION_ROOT"]),
        app_version=INTRO_HOST_VERSION,
        source=InstallSource(kind=SOURCE_LOCAL, accepted_unverified=True),
    )
    return archive


def overlay_info(plotter):
    """场景里入场叠加层 actor 的点数、面片数与不透明度；没有就返回 None。"""
    actors = getattr(plotter, "actors", None) or {}
    actor = actors.get(OVERLAY_NAME)
    if actor is None:
        return None
    info = {"opacity": None, "points": -1, "cells": -1}
    try:
        info["opacity"] = round(float(actor.GetProperty().GetOpacity()), 4)
    except Exception:
        pass
    try:
        mesh = actor.GetMapper().GetInput()
        info["points"] = int(mesh.GetNumberOfPoints())
        info["cells"] = int(mesh.GetNumberOfCells())
    except Exception:
        pass
    return info


def volume_visible(window):
    volume = getattr(getattr(window, "volume_session", None), "volume", None)
    if volume is None:
        return None
    try:
        return bool(volume.GetVisibility())
    except Exception:
        return None


def volume_wiring(window):
    """体渲染的接线：标量分量数、独立分量开关、不透明度折线点数与是否有揭示通道。"""
    session = getattr(window, "volume_session", None)
    volume = getattr(session, "volume", None)
    if volume is None:
        return None
    info = {
        "components": None,
        "independent": None,
        "opacity_points": None,
        "reveal": bool(getattr(session, "_reveal", None) is not None),
    }
    try:
        scalars = volume.mapper.GetInput().GetPointData().GetScalars()
        info["components"] = int(scalars.GetNumberOfComponents())
    except Exception:
        pass
    try:
        prop = volume.GetProperty()
        info["independent"] = int(prop.GetIndependentComponents())
        info["opacity_points"] = int(prop.GetScalarOpacity().GetSize())
    except Exception:
        pass
    return info


def wiring_matches(before, after):
    """结束后的接线与入场开始前一致，并且揭示通道已经摘掉。

    真实会话自己就可能带着二分量通道（显示通道），所以基准取入场开始前记下的接线，
    而不是假定单分量。
    """
    if before is None or after is None:
        return False
    keys = ("components", "independent", "opacity_points")
    return (
        all(before.get(key) == after.get(key) for key in keys)
        and after.get("reveal") is False
    )


def wiring_is_revealing(info):
    """二分量揭示通道正在接管体渲染。"""
    return bool(
        info is not None
        and info.get("components") == 2
        and info.get("independent") == 0
        and info.get("reveal") is True
    )


def read_pixels(path):
    from matplotlib import image as mp_image

    return np.asarray(mp_image.imread(str(path)), dtype=np.float64)


def mean_luminance(path):
    """截图的平均亮度（0~1）；读不出来就返回 None。"""
    try:
        pixels = read_pixels(path)
    except Exception:
        return None
    if pixels.ndim < 2:
        return None
    rgb = pixels[..., :3] if pixels.shape[-1] >= 3 else pixels
    return float(rgb.mean())


def framebuffer_pixels(plotter):
    """当前帧缓冲的 RGB 像素（0~1）；只读现有画面，自己不触发渲染。

    关掉 vtkWindowToImageFilter 的 ShouldRenderWindow：读的是已经画好的那一帧。
    取证本身不能再画一次，否则就会把完整数据体画到屏幕上。
    """
    try:
        from vtkmodules.util.numpy_support import vtk_to_numpy
        from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter
    except Exception:
        try:
            from vtk.util.numpy_support import vtk_to_numpy
            from vtk import vtkWindowToImageFilter
        except Exception:
            return None
    try:
        capture = vtkWindowToImageFilter()
        capture.SetInput(plotter.ren_win)
        capture.SetInputBufferTypeToRGB()
        # 关掉重渲染的方法名随 VTK 版本而变；两个都没有就放弃取证，不给可能触发
        # 渲染的读数。
        if hasattr(capture, "SetShouldRerender"):
            capture.SetShouldRerender(False)
        elif hasattr(capture, "SetShouldRenderWindow"):
            capture.SetShouldRenderWindow(False)
        else:
            return None
        capture.ReadFrontBufferOn()
        capture.Modified()
        capture.Update()
        image = capture.GetOutput()
        dims = image.GetDimensions()
        scalars = image.GetPointData().GetScalars()
        if scalars is None or dims[0] <= 0 or dims[1] <= 0:
            return None
        pixels = vtk_to_numpy(scalars).reshape(dims[1], dims[0], -1)[..., :3]
        return np.asarray(pixels, dtype=np.float64) / 255.0
    except Exception:
        return None


def framebuffer_luminance(plotter):
    """当前帧缓冲的平均亮度（0~1）；读不到像素时返回 None。"""
    pixels = framebuffer_pixels(plotter)
    return None if pixels is None else float(pixels.mean())


def data_checksum(window):
    data = getattr(getattr(window, "volume_session", None), "level_data", None)
    if data is None:
        return ""
    array = np.ascontiguousarray(np.asarray(data))
    return hashlib.sha1(array.tobytes()).hexdigest()


def invoke_interaction(window):
    """在真实交互器上触发 StartInteractionEvent，等价于用户开始拖动视角。

    PyVista 的 iren 是包装对象，触发事件要落到它包着的 VTK 交互器上；
    返回 (是否触发成功, 实际走的路径)。
    """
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


class Context:
    def __init__(self, **kwargs):
        self.window = None
        self.args = None
        self.app = None
        self.session = None
        self.plugin = None
        self.pinned = False
        self.archive = None
        self.duration = 2.2
        self.begin_calls = 0
        self.begin_time = 0.0
        self.stage = ""
        self.stage_started = 0.0
        self.frames = []
        self.captures = {}
        self.checksum_before = ""
        self.auto_seen_active = False
        self.auto_checked = False
        self.replay_requested = False
        self.replay_seen_active = False
        self.replay_begin = 0
        self.replay_time = 0.0
        self.rerender_requested = False
        self.rerender_time = 0.0
        self.cancel_requested = False
        self.cancel_fired = False
        self.cancel_time = 0.0
        self.cancel_fired_at = 0.0
        self.exit_code = 0
        #: 当前这次入场逐帧样本；每次开始播放时清空。
        self.samples = []
        #: 每次入场结束后的逐帧样本，按前缀归档。
        self.runs = {}
        #: 叠加层最近一次画出的粒子数（由 show 的包装记录）。
        self.last_alive = 0
        #: 本次入场开始前的体渲染接线（结束后的接线与它比较）与一次性准备耗时。
        self.wiring_before = None
        self.preroll_ms = 0.0
        #: 加载路径的取证窗口：新体数据接进管线之后、入场启动结束之前。
        self.load_window_open = False
        #: 窗口内、揭示通道挂上之前发生的渲染次数（自动入场的闪屏取证）。
        self.pre_intro_renders = 0
        #: 自动入场开始前帧缓冲的平均亮度（只读现有画面）。
        self.begin_luminance = None
        #: 性能测量阶段的状态，按点数归档。
        self.perf = {}
        #: 设置入口阶段：第一步关掉对话框后，等事件循环销毁面板再回来核对。
        self.settings_done = False
        #: 第 0 帧没有信号时选中的帧，以及每帧的非零体素数。
        self.signal_frame = None
        self.signal_counts = ()
        self.frame_state = {}
        #: 组合验收每一步的状态，按阶段名归档。
        self.combos = {}
        #: 自动入场所在帧是否没有信号；没有时依赖画面内容的判定只记录、不判定。
        self.auto_frame_empty = False
        #: 每次入场开始前的帧缓冲像素（逐像素核对闪屏）与本次入场前的强度校验值。
        self.begin_pixels = None
        self.run_checksum = ""
        #: 组合状态用到的备份：NaN 区块、裁剪范围、增强区域 id。
        self.nan_backup = None
        self.clip_bounds = None
        self.enhance_region_id = None
        self.__dict__.update(kwargs)

    # -- 截图与取证 ---------------------------------------------------
    def capture(self, name, fraction, *, window_shot=True):
        scene = self.args.output_dir / (name + "_scene.png")
        window_path = self.args.output_dir / (name + "_window.png")
        info = overlay_info(self.window.plotter)
        wiring = volume_wiring(self.window)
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
            "overlay": info,
            "volume_visible": volume_visible(self.window),
            "wiring": wiring,
            "luminance": mean_luminance(scene),
            "scene": str(scene),
            "window": str(window_path) if window_shot else "",
        }
        self.frames.append(entry)
        self.captures[name] = entry
        return entry

    def capture_at(self, prefix, elapsed, targets):
        """每次轮询最多补一张：进度已过目标点的那一张，按顺序取最早的一张。"""
        fraction = min(1.0, elapsed / max(self.duration, 1e-3))
        for name, target in targets:
            key = prefix + "_" + name
            if key in self.captures:
                continue
            if fraction >= target:
                self.capture(key, fraction, window_shot=name in WINDOW_SHOTS)
            return

    def verify_end_state(self, prefix, label):
        overlay = overlay_info(self.window.plotter)
        visible = volume_visible(self.window)
        wiring = volume_wiring(self.window)
        record(
            label + "结束后叠加层已移除",
            overlay is None,
            json.dumps(overlay, ensure_ascii=False),
        )
        record(label + "结束后真实体素可见", visible is True, str(visible))
        record(
            label + "结束后不透明度回到基准（接线与入场前一致，揭示通道已摘掉）",
            wiring_matches(self.wiring_before, wiring),
            "入场前 "
            + json.dumps(self.wiring_before, ensure_ascii=False)
            + "；结束后 "
            + json.dumps(wiring, ensure_ascii=False),
        )
        self.capture(prefix + "_final", 1.0, window_shot=True)

    # -- 阶段调度 -----------------------------------------------------
    def next_stage(self):
        order = [
            "load",
            "auto",
            "rerender",
            "frame",
            "auto_signal",
            "settings",
            "replay",
            "combo_nan",
            "combo_clip",
            "combo_lock",
            "combo_enhance",
            "combo_all",
            "perf60",
            "perf200",
            "cancel",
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


def check_reveal(ctx, label, prefix):
    """逐帧样本与截图：同步、耗时、亮度收敛与单帧突变。"""
    samples = ctx.runs.get(prefix, [])
    record(label + "逐帧记录了揭示进度", len(samples) >= 10, str(len(samples)) + " 帧")
    if not samples:
        return
    total = int(samples[0]["total"])
    window = [
        item
        for item in samples
        if item["progress"] >= REVEAL_START and item["revealed"] is not None
    ]
    record(label + "揭示窗口内有逐帧样本", len(window) >= 5, str(len(window)) + " 帧")
    if window:
        differences = [
            abs((1.0 - item["alive"] / max(total, 1)) - item["revealed"]) for item in window
        ]
        record(
            label + "揭示与粒子淡出同步（差值 ≤ 10 个百分点）",
            max(differences) <= SYNC_TOLERANCE,
            "最大差值 " + format(max(differences), ".3f"),
        )
        record(
            label + "进度 1 之前可见体素基本点亮",
            window[-1]["revealed"] >= 0.9,
            "末帧已点亮 " + format(window[-1]["revealed"], ".3f"),
        )
        record(
            label + "粒子落位之前没有体素被点亮",
            all(item["revealed"] == 0.0 for item in samples if item["progress"] < REVEAL_START),
            "",
        )
    frame_ms = [item["frame_ms"] for item in samples if item["frame_ms"] is not None]
    if frame_ms:
        # 这一段要截图，截图会挤占动画时间：耗时只作参考，判定在 perf60 / perf200。
        info(
            label
            + "每帧耗时（受截图干扰，仅供参考）：最大 "
            + format(max(frame_ms), ".1f")
            + " ms，中位 "
            + format(float(np.median(frame_ms)), ".1f")
            + " ms；一次性准备 "
            + format(ctx.preroll_ms, ".1f")
            + " ms"
        )
    series = [
        (entry["fraction"], entry["luminance"])
        for entry in ctx.frames
        if entry["name"].startswith(prefix + "_") and entry["luminance"] is not None
    ]
    if len(series) >= 3 and series[-1][1] > 0.0:
        final = series[-1][1]
        steps = [abs(b[1] - a[1]) / final for a, b in zip(series, series[1:])]
        record(
            label + "画面亮度没有单帧突变（单步 ≤ 0.30 × 终值）",
            max(steps) <= STEP_TOLERANCE,
            "最大单步 " + format(max(steps), ".3f") + " × 终值",
        )
        window_series = [value for fraction, value in series if fraction >= REVEAL_START]
        monotone = all(
            b >= a - MONOTONE_TOLERANCE * final
            for a, b in zip(window_series, window_series[1:])
        )
        converged = bool(window_series) and abs(window_series[-1] - final) <= CONVERGE_TOLERANCE * final
        record(
            label + "揭示窗口内亮度单调收敛到终值",
            monotone and converged,
            " -> ".join(format(value, ".4f") for value in window_series + [final]),
        )


def stage_load(ctx):
    ctx.window.load_data(str(ctx.args.data))
    return True


def stage_auto(ctx):
    """加载后的第一次三维渲染之后，主窗口自动发起一次入场。"""
    session = ctx.session
    if ctx.begin_calls == 0:
        return False
    if ctx.begin_calls > 1:
        record("自动入场只发起一次", False, "begin_volume_intro 被调用 " + str(ctx.begin_calls) + " 次")
        return True
    if session.intro_active:
        ctx.auto_seen_active = True
        elapsed = time.perf_counter() - ctx.begin_time
        ctx.capture_at("auto", elapsed, CAPTURE_TARGETS)
        if not ctx.auto_checked:
            ctx.auto_checked = True
            overlay = overlay_info(ctx.window.plotter)
            wiring = volume_wiring(ctx.window)
            record("自动入场期间叠加层在场景里", overlay is not None, json.dumps(overlay, ensure_ascii=False))
            record(
                "入场期间真实体素由揭示通道接管",
                wiring_is_revealing(wiring),
                json.dumps(wiring, ensure_ascii=False),
            )
            # 触发来源：数据源层置的入场标志已被主窗口取走；仍在说明不是加载数据触发的。
            armed = bool(ctx.window.__dict__.get("_pending_volume_intro", False))
            record(
                "入场由加载数据触发",
                not armed,
                "入场标志已取走" if not armed else "入场标志仍在",
            )
            in_3d = ctx.window.left_display_stack.currentWidget() is ctx.window.plotter
            record("入场开始时处于三维视图", in_3d, "")
        return False
    if not ctx.auto_seen_active:
        if time.perf_counter() - ctx.begin_time > ctx.duration + 2.0:
            record("自动入场真正开始播放", False, "宿主发起了入场，但没有进入播放状态")
            return True
        return False
    ctx.runs["auto"] = ctx.samples
    ctx.verify_end_state("auto", "自动入场")
    record(
        "自动入场第一帧之前没有渲染出完整数据体",
        ctx.pre_intro_renders == 0,
        "入场前渲染 " + str(ctx.pre_intro_renders) + " 次",
    )
    nonzero, peak = frame_signal(ctx.window)
    ctx.auto_frame_empty = nonzero == 0
    if ctx.auto_frame_empty:
        info(
            "自动入场所在帧没有信号（非零体素 0）：揭示同步、亮度收敛与入场前闪屏只记录、不判定；"
            "这些项改在「有信号帧的加载路径入场」阶段判定"
        )
    else:
        check_reveal(ctx, "自动入场", "auto")
        check_pre_intro_pixels(ctx, "自动入场", "auto")
    ctx.checksum_before = data_checksum(ctx.window)
    return True


def stage_rerender(ctx):
    """入场结束后做一次普通刷新：画面应与入场刚结束时逐像素一致。"""
    if not ctx.rerender_requested:
        ctx.rerender_requested = True
        ctx.rerender_time = time.perf_counter()
        from bandscope.rendering.refresh_pipeline import RefreshCause, RenderQuality

        ctx.window.request_refresh(
            RefreshCause.TRANSFER_FUNCTION, RenderQuality.EXACT, immediate=True
        )
        return False
    if time.perf_counter() - ctx.rerender_time < RERENDER_WAIT_S:
        return False
    after = ctx.capture("auto_rerender", 1.0, window_shot=False)
    before = ctx.captures["auto_final"]
    try:
        first = read_pixels(before["scene"])
        second = read_pixels(after["scene"])
        difference = float(np.abs(first - second).max()) if first.shape == second.shape else None
        identical = difference is not None and difference <= 1.0 / 255.0
    except Exception as exc:
        identical, difference = False, str(exc)
    record(
        "普通刷新后画面与入场结束时一致",
        identical,
        "最大像素差 " + str(difference),
    )
    return True


def refresh_cause(name):
    """按名字取刷新原因枚举（延迟导入，避免脚本导入阶段就拉起渲染管线）。"""
    from bandscope.rendering.refresh_pipeline import RefreshCause

    return getattr(RefreshCause, name)


def request_exact(ctx, cause):
    """触发一次精确刷新。"""
    from bandscope.rendering.refresh_pipeline import RenderQuality

    ctx.window.request_refresh(cause, RenderQuality.EXACT, immediate=True)


def render_settled(ctx, state):
    """改状态或换帧之后等渲染落定：就绪、计数不再变化并静默一小段时间。"""
    window = ctx.window
    session = getattr(window, "volume_session", None)
    now = time.perf_counter()
    state.setdefault("since", now)
    state.setdefault("changed", now)
    if now - state["since"] > SETTLE_TIMEOUT_S:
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
    return (now - state["changed"]) >= SETTLE_QUIET_S and (now - state["since"]) >= SETTLE_MIN_S


def frame_signal(window):
    """当前渲染帧的非零体素数与最大值；没有数据时返回 (0, 0.0)。"""
    data = getattr(getattr(window, "volume_session", None), "level_data", None)
    if data is None:
        return 0, 0.0
    array = np.asarray(data)
    if array.size == 0:
        return 0, 0.0
    finite = array[np.isfinite(array)]
    if finite.size == 0:
        return 0, 0.0
    return int(np.count_nonzero(finite)), float(finite.max())


def check_pre_intro_pixels(ctx, label, prefix):
    """入场开始前的帧缓冲与入场结束后的完整画面逐像素不同：没有闪过完整数据体。"""
    pre = ctx.begin_pixels
    final = ctx.captures.get(prefix + "_final", {}).get("scene")
    if pre is None or not final:
        record(label + "入场开始前帧缓冲不是完整数据体（逐像素）", False, "读不到入场前的帧缓冲")
        return
    try:
        after = read_pixels(final)[..., :3]
    except Exception as exc:
        record(label + "入场开始前帧缓冲不是完整数据体（逐像素）", False, str(exc))
        return
    if pre.shape != after.shape:
        record(
            label + "入场开始前帧缓冲不是完整数据体（逐像素）",
            False,
            "帧缓冲 %s 与截图 %s 尺寸不一致" % (pre.shape, after.shape),
        )
        return
    changed = float((np.abs(pre - after).max(axis=-1) > 1.0 / 255.0).mean())
    record(
        label + "入场开始前帧缓冲不是完整数据体（逐像素）",
        changed > PRE_INTRO_PIXEL_TOLERANCE,
        "差异像素占比 "
        + format(changed, ".4f")
        + "；入场前平均亮度 "
        + format(float(pre.mean()), ".4f")
        + "，完整画面 "
        + format(float(after.mean()), ".4f"),
    )


def compare_scenes(ctx, first_name, second_name):
    """两张三维截图是否逐像素一致；返回 (是否一致, 说明)。"""
    first = ctx.captures.get(first_name, {}).get("scene")
    second = ctx.captures.get(second_name, {}).get("scene")
    if not first or not second:
        return False, "缺少截图"
    try:
        a = read_pixels(first)
        b = read_pixels(second)
        difference = float(np.abs(a - b).max()) if a.shape == b.shape else None
    except Exception as exc:
        return False, str(exc)
    return (difference is not None and difference <= 1.0 / 255.0), "最大像素差 " + str(difference)


def stage_frame(ctx):
    """第 0 帧没有信号时切到非零体素最多的那一帧；之后的阶段都在这一帧上做。"""
    window = ctx.window
    state = ctx.frame_state
    if ctx.signal_frame is None:
        raw = np.asarray(window.original_raw_data)
        counts = [int(np.count_nonzero(raw[..., index])) for index in range(raw.shape[3])]
        best = int(np.argmax(counts))
        ctx.signal_frame = best
        ctx.signal_counts = tuple(counts)
        record(
            "数据帧信号统计",
            counts[best] > 0,
            "共 %d 帧，有信号 %d 帧；最密帧 %d（非零体素 %d），第 0 帧非零体素 %d"
            % (
                len(counts),
                sum(1 for value in counts if value),
                best,
                counts[best],
                counts[0],
            ),
        )
        if counts[best] <= 0:
            return True
        window.timeline_bar.slider_time.setValue(best)
        window.flush_time_slider_refresh()
        state.clear()
        return False
    if not render_settled(ctx, state):
        return False
    nonzero, peak = frame_signal(window)
    record(
        "已切到有信号的帧",
        nonzero > 0 and not state.get("timeout"),
        "帧 %d，非零体素 %d，最大值 %.3f%s"
        % (ctx.signal_frame, nonzero, peak, "；等待渲染落定超时" if state.get("timeout") else ""),
    )
    return True


def stage_auto_signal(ctx):
    """在有信号的帧上再走一次「加载路径」的入场：重放待播标志并触发数据源刷新。"""
    session = ctx.session
    state = ctx.combos.setdefault(
        "auto_signal", {"phase": "arm", "begin": 0, "time": 0.0, "seen": False}
    )
    if state["phase"] == "arm":
        state["phase"] = "wait"
        state["begin"] = ctx.begin_calls
        state["time"] = time.perf_counter()
        state["pre_renders"] = ctx.pre_intro_renders
        ctx.window._pending_volume_intro = True
        request_exact(ctx, refresh_cause("DATA_SOURCE"))
        return False
    if state["phase"] == "wait":
        if ctx.begin_calls <= state["begin"]:
            if time.perf_counter() - state["time"] > 60.0:
                record("有信号帧的加载路径入场被宿主发起", False, "60 秒内没有发起入场")
                return True
            return False
        state["phase"] = "play"
        ctx.duration = float(ctx.plugin.volume_intro_duration())
        return False
    if session.intro_active:
        state["seen"] = True
        ctx.capture_at("auto_signal", time.perf_counter() - ctx.begin_time, COMBO_TARGETS)
        return False
    if not state["seen"]:
        if time.perf_counter() - ctx.begin_time > ctx.duration + 2.0:
            record("有信号帧的加载路径入场真正开始播放", False, "宿主发起了入场，但没有进入播放状态")
            return True
        return False
    ctx.runs["auto_signal"] = ctx.samples
    ctx.verify_end_state("auto_signal", "有信号帧的加载路径入场")
    check_reveal(ctx, "有信号帧的加载路径入场", "auto_signal")
    check_pre_intro_pixels(ctx, "有信号帧的加载路径入场", "auto_signal")
    record(
        "有信号帧的加载路径入场第一帧之前没有渲染出完整数据体",
        ctx.pre_intro_renders == state["pre_renders"],
        "入场前渲染 " + str(ctx.pre_intro_renders - state["pre_renders"]) + " 次",
    )
    return True


def setup_nan(ctx):
    """在来源数据里挖一块 NaN：让体渲染走掩膜路径（finite_flat 与掩膜 mapper）。"""
    window = ctx.window
    array = window.original_raw_data
    if not array.flags.writeable:
        array = np.array(array, dtype=array.dtype, copy=True)
        window.original_raw_data = array
    shape = array.shape[:3]
    sl = tuple(slice(size // 3, size // 3 + max(size // 6, 1)) for size in shape)
    block = array[sl + (slice(None),)]
    ctx.nan_backup = (sl, np.array(block, copy=True))
    block[...] = np.nan
    request_exact(ctx, refresh_cause("DATA_SOURCE"))
    return "NaN 区块 %s" % (sl,)


def evidence_nan(ctx):
    session = ctx.window.volume_session
    data = np.asarray(session.level_data)
    nan_count = int(np.isnan(data).sum())
    ok = bool(session.has_mask) and nan_count > 0 and session.finite_flat is not None
    return ok, "has_mask=%s，NaN 体素 %d，finite_flat=%s" % (
        session.has_mask,
        nan_count,
        session.finite_flat is not None,
    )


def teardown_nan(ctx):
    if ctx.nan_backup is None:
        return
    sl, values = ctx.nan_backup
    ctx.window.original_raw_data[sl + (slice(None),)] = values
    ctx.nan_backup = None
    request_exact(ctx, refresh_cause("DATA_SOURCE"))


def setup_clip(ctx):
    """给主页设裁剪范围：体渲染挂上裁剪平面。"""
    window = ctx.window
    spec = window.left_workspace.current_spec()
    shape = window.original_raw_data.shape[:3]
    bounds = [
        shape[0] // 4,
        shape[0] - 1 - shape[0] // 4,
        shape[1] // 4,
        shape[1] - 1 - shape[1] // 4,
        shape[2] // 4,
        shape[2] - 1 - shape[2] // 4,
    ]
    ctx.clip_bounds = list(bounds)
    window.clip_ranges = list(bounds)
    spec.params["clip_ranges"] = list(bounds)
    request_exact(ctx, refresh_cause("GEOMETRY"))
    return "clip_ranges=%s" % (bounds,)


def evidence_clip(ctx):
    session = ctx.window.volume_session
    signature = getattr(session, "_clip_signature", None)
    try:
        planes = int(session.volume.mapper.GetClippingPlanes().GetNumberOfItems())
    except Exception:
        planes = -1
    ok = signature is not None and planes > 0
    return ok, "clip 签名 %s，裁剪平面 %d 个" % (signature, planes)


def teardown_clip(ctx):
    window = ctx.window
    spec = window.left_workspace.current_spec()
    ctx.clip_bounds = None
    window.clip_ranges = None
    spec.params["clip_ranges"] = None
    request_exact(ctx, refresh_cause("GEOMETRY"))


def setup_lock(ctx):
    """点下「显示对象」行的锁形按钮：色带按当前数据范围锁定。"""
    from bandscope.rendering.render_core import VisualEngine

    button = ctx.window.page_render.btn_lock
    if not button.isChecked():
        button.click()
    request_exact(ctx, refresh_cause("TRANSFER_FUNCTION"))
    return "锁定范围 %s" % (VisualEngine.locked_data_range(),)


def evidence_lock(ctx):
    from bandscope.rendering.render_core import VisualEngine

    locked = VisualEngine.locked_data_range()
    return locked is not None, "locked_data_range=%s" % (locked,)


def teardown_lock(ctx):
    button = ctx.window.page_render.btn_lock
    if button.isChecked():
        button.click()
    request_exact(ctx, refresh_cause("TRANSFER_FUNCTION"))


def setup_enhance(ctx):
    """添加一个局部增强区域：体渲染走显示通道（display_channel）。"""
    window = ctx.window
    window._add_enhancement_region()
    state = window._enhancement_state()
    regions = list(state.get("regions", ())) if state else []
    ctx.enhance_region_id = regions[-1]["region_id"] if regions else None
    request_exact(ctx, refresh_cause("DISPLAY_MAPPING"))
    return "增强区域 %s" % (ctx.enhance_region_id,)


def evidence_enhance(ctx):
    session = ctx.window.volume_session
    state = ctx.window._enhancement_state()
    regions = list(state.get("regions", ())) if state else []
    ok = bool(regions) and session.display_channel is not None
    return ok, "区域 %d 个，display_channel=%s" % (len(regions), session.display_channel is not None)


def teardown_enhance(ctx):
    window = ctx.window
    if ctx.enhance_region_id:
        window._delete_enhancement_region(ctx.enhance_region_id)
        ctx.enhance_region_id = None
    request_exact(ctx, refresh_cause("DISPLAY_MAPPING"))


def setup_all(ctx):
    """四种状态同时打开：NaN 掩码、裁剪平面、局部增强，最后锁定色带。"""
    return "；".join([setup_nan(ctx), setup_clip(ctx), setup_enhance(ctx), setup_lock(ctx)])


def evidence_all(ctx):
    results = [
        evidence_nan(ctx),
        evidence_clip(ctx),
        evidence_enhance(ctx),
        evidence_lock(ctx),
    ]
    return all(ok for ok, _ in results), "；".join(detail for _, detail in results)


def teardown_all(ctx):
    """按相反顺序撤销：先解锁，再删增强区域（删除本身也会解除全局锁定），再去裁剪与 NaN。"""
    teardown_lock(ctx)
    teardown_enhance(ctx)
    teardown_clip(ctx)
    teardown_nan(ctx)


def stage_combo(ctx, key, label, setup, evidence, teardown):
    """一种状态下重播入场：准备状态 → 记录状态证据 → 播放 → 收尾核对 → 撤销状态。"""
    session = ctx.session
    state = ctx.combos.setdefault(key, {"phase": "setup"})
    if state["phase"] == "setup":
        try:
            state["detail"] = setup(ctx)
        except Exception:
            record(label + "状态准备", False, traceback.format_exc())
            state["phase"] = "done"
            state["after"] = {}
            return False
        state["phase"] = "settle"
        state["settle"] = {}
        return False
    if state["phase"] == "settle":
        if not render_settled(ctx, state["settle"]):
            return False
        ok, detail = evidence(ctx)
        record(label + "状态确实生效", ok, str(state.get("detail", "")) + "；" + detail)
        ctx.plugin.restore_settings(COMBO_PARAMS)
        ctx.duration = float(ctx.plugin.volume_intro_duration())
        state["begin"] = ctx.begin_calls
        state["time"] = time.perf_counter()
        started = session.replay_volume_intro()
        record(
            label + "入场开始播放",
            bool(started),
            "声明 %d 粒子 / %.1f 秒" % (ctx.plugin.volume_intro_point_count(), ctx.duration),
        )
        state["phase"] = "play" if started else "teardown"
        state["seen"] = False
        return False
    if state["phase"] == "play":
        if ctx.begin_calls <= state["begin"]:
            record(label + "入场开始播放", False, "宿主没有开始新的入场")
            state["phase"] = "teardown"
            return False
        if session.intro_active:
            state["seen"] = True
            ctx.capture_at(key, time.perf_counter() - ctx.begin_time, COMBO_TARGETS)
            return False
        if not state["seen"]:
            if time.perf_counter() - state["time"] > ctx.duration + 4.0:
                record(label + "入场真正开始播放", False, "宿主开始了入场，但没有进入播放状态")
                state["phase"] = "teardown"
                return False
            return False
        ctx.runs[key] = ctx.samples
        ctx.verify_end_state(key, label)
        check_reveal(ctx, label, key)
        after = data_checksum(ctx.window)
        record(
            label + "入场前后原始强度逐位不变",
            bool(ctx.run_checksum) and after == ctx.run_checksum,
            "sha1 " + str(ctx.run_checksum)[:12] + " -> " + str(after)[:12],
        )
        request_exact(ctx, refresh_cause("TRANSFER_FUNCTION"))
        state["phase"] = "rerender"
        state["rerender"] = {}
        return False
    if state["phase"] == "rerender":
        if not render_settled(ctx, state["rerender"]):
            return False
        ctx.capture(key + "_rerender", 1.0, window_shot=False)
        identical, detail = compare_scenes(ctx, key + "_final", key + "_rerender")
        record(label + "结束后普通刷新与入场结束画面逐像素一致", identical, detail)
        state["phase"] = "teardown"
        return False
    if state["phase"] == "teardown":
        try:
            teardown(ctx)
        except Exception:
            record(label + "状态撤销", False, traceback.format_exc())
        state["phase"] = "done"
        state["after"] = {}
        return False
    if not render_settled(ctx, state["after"]):
        return False
    return True

def plugin_manager_entry(ctx):
    """打开「设置 → 应用管理 → 插件管理」，返回（插件管理面板, 本插件条目末尾的设置入口）。"""
    from bandscope.extensions.plugin_dialog import SETTINGS_COLUMN

    plugin_panel = ctx.window.open_plugin_manager()
    ctx.app.processEvents()
    if plugin_panel is None:
        return None, None
    row = plugin_panel._row_for_plugin(PLUGIN_ID)
    entry = plugin_panel.table.cellWidget(row, SETTINGS_COLUMN) if row >= 0 else None
    return plugin_panel, entry


def card_replay_button(ctx):
    """外观页卡片里的「重播入场效果」按钮；经宿主挂出的卡片找，不碰插件私有字段。"""
    from PyQt5.QtWidgets import QPushButton

    card = ctx.session._cards.get(PLUGIN_ID)
    if card is None:
        return None
    for button in card.findChildren(QPushButton):
        if button.text() == "重播入场效果":
            return button
    return None


def stage_settings(ctx):
    """插件管理条目末尾的「设置」入口：参数面板、即时生效、保存默认值与关闭丢弃。"""
    from PyQt5.QtWidgets import QScrollArea

    from bandscope.extensions.ui import SyncedSlider, SyncedSwitch

    if ctx.settings_done:
        # 第二步：事件循环已经处理完面板销毁，未保存的改动应当已经丢弃。
        plugin_panel, entry = plugin_manager_entry(ctx)
        declared = (
            ctx.plugin.volume_intro_point_count() == REPLAY_POINTS
            and abs(ctx.plugin.volume_intro_duration() - REPLAY_DURATION) < 1e-6
        )
        record(
            "关闭对话框后未保存的改动已丢弃",
            declared,
            "声明 "
            + str(ctx.plugin.volume_intro_point_count())
            + " 粒子 / "
            + str(ctx.plugin.volume_intro_duration())
            + " 秒",
        )
        dialog = None
        panel = None
        if entry is not None:
            entry.click()
            ctx.app.processEvents()
            dialog = plugin_panel._settings_dialogs.get(PLUGIN_ID)
            panel = dialog.panel() if dialog is not None else None
        shown = bool(
            panel is not None
            and panel._sliders["points"][0].value() == int(round(REPLAY_POINTS * 0.001))
            and panel._sliders["duration"][0].value() == int(round(REPLAY_DURATION * 10))
            and panel._sliders["spread"][0].value() == int(round(REPLAY_SPREAD * 10))
        )
        record("重新打开设置对话框显示已保存的默认值", shown, "")
        if dialog is not None:
            dialog.close()
        if ctx.window.settings_dialog is not None:
            ctx.window.settings_dialog.close()
        ctx.app.processEvents()
        return True

    plugin_panel, entry = plugin_manager_entry(ctx)
    record(
        "插件管理条目末尾提供本插件的设置入口",
        entry is not None and entry.isEnabled(),
        "" if entry is not None else "没有找到入口按钮",
    )
    if entry is None:
        return True
    entry.click()
    ctx.app.processEvents()
    dialog = plugin_panel._settings_dialogs.get(PLUGIN_ID)
    panel = dialog.panel() if dialog is not None else None
    record(
        "设置入口弹出本插件的设置对话框",
        dialog is not None and dialog.isVisible() and PLUGIN_ID in dialog.windowTitle(),
        "" if dialog is None else dialog.windowTitle(),
    )
    if panel is None:
        return True
    sliders = sorted(getattr(panel, "_sliders", {}) or {})
    record(
        "设置面板包含两个开关、七个滑块与恢复默认",
        sliders == [
            "duration", "exit_duration", "magnet", "points", "size", "spread", "swirl"
        ]
        and hasattr(panel, "switch_enabled")
        and hasattr(panel, "switch_exit")
        and hasattr(panel, "btn_reset"),
        "滑块 " + ", ".join(sliders),
    )
    record("设置面板不含重播入口", not hasattr(panel, "btn_replay"), "")
    card = ctx.session._cards.get(PLUGIN_ID)
    card_sliders = len(card.findChildren(SyncedSlider)) if card is not None else -1
    card_switches = len(card.findChildren(SyncedSwitch)) if card is not None else -1
    record(
        "外观页卡片只剩重播入口",
        card_replay_button(ctx) is not None and card_sliders == 0 and card_switches == 0,
        "滑块 " + str(card_sliders) + " 个，开关 " + str(card_switches) + " 个",
    )

    panel._sliders["duration"][0].setValue(int(round(REPLAY_DURATION * 10)))
    panel._sliders["points"][0].setValue(int(round(REPLAY_POINTS * 0.001)))
    panel._sliders["spread"][0].setValue(int(round(REPLAY_SPREAD * 10)))
    record(
        "对话框里的改动立即对下一次入场生效",
        ctx.plugin.volume_intro_point_count() == REPLAY_POINTS
        and abs(ctx.plugin.volume_intro_duration() - REPLAY_DURATION) < 1e-6,
        "声明 "
        + str(ctx.plugin.volume_intro_point_count())
        + " 粒子 / "
        + str(ctx.plugin.volume_intro_duration())
        + " 秒",
    )
    dialog.btn_save.click()
    ctx.app.processEvents()
    saved = ctx.session.derived_defaults(PLUGIN_ID)
    record(
        "「保存为新建默认值」写入本机设置",
        saved.get("points") == REPLAY_POINTS
        and abs(float(saved.get("duration", 0.0)) - REPLAY_DURATION) < 1e-6
        and abs(float(saved.get("spread", 0.0)) - REPLAY_SPREAD) < 1e-6,
        json.dumps(saved, ensure_ascii=False, sort_keys=True),
    )
    # 面板比滚动区视口宽时右侧会被视口裁掉，只剩一条细横向滚动条能拖过去：靠尺寸断言发现。
    scroll = dialog.findChild(QScrollArea)
    viewport_width = scroll.viewport().width() if scroll is not None else -1
    overflow = []
    if panel.width() > viewport_width:
        overflow.append("面板 %d > 视口 %d" % (panel.width(), viewport_width))
    for name, (_slider, value_label, _spec) in panel._sliders.items():
        if value_label.geometry().right() >= viewport_width:
            overflow.append(name + " 数值被裁")
    record(
        "设置面板完整落在对话框视口内（不横向裁切）",
        not overflow,
        "；".join(overflow) if overflow else "面板 %d / 视口 %d" % (panel.width(), viewport_width),
    )
    try:
        dialog.grab().save(str(ctx.args.output_dir / "settings_dialog.png"))
        ctx.window.settings_dialog.grab().save(str(ctx.args.output_dir / "plugin_manager.png"))
    except Exception as exc:
        info("设置入口截图失败：" + str(exc))
    # 再改一次但不保存：关闭对话框后应当回到已保存的值。
    panel._sliders["points"][0].setValue(60)
    record(
        "未保存的改动同样立即生效",
        ctx.plugin.volume_intro_point_count() == 60000,
        "声明 " + str(ctx.plugin.volume_intro_point_count()) + " 粒子",
    )
    dialog.close()
    ctx.app.processEvents()
    ctx.settings_done = True
    return False


def stage_replay(ctx):
    """用设置入口里保存的参数（长时长、20 万粒子），点外观页卡片再播一次。"""
    session = ctx.session
    if not ctx.replay_requested:
        ctx.replay_requested = True
        ctx.duration = float(ctx.plugin.volume_intro_duration())
        record(
            "重播使用设置入口里保存的参数",
            ctx.plugin.volume_intro_point_count() == REPLAY_POINTS
            and abs(ctx.duration - REPLAY_DURATION) < 1e-6,
            "声明时长 " + str(ctx.duration) + " 秒，" + str(ctx.plugin.volume_intro_point_count()) + " 粒子",
        )
        ctx.replay_begin = ctx.begin_calls
        ctx.replay_time = time.perf_counter()
        button = card_replay_button(ctx)
        started = False
        if button is not None:
            button.click()
            started = bool(session.intro_active)
        record(
            "点击外观页卡片的「重播入场效果」",
            started,
            "" if button is not None else "没有找到按钮",
        )
        return not started
    if ctx.begin_calls <= ctx.replay_begin:
        record("重播发起了一次新的入场", False, "宿主没有开始新的入场")
        return True
    if session.intro_active:
        ctx.replay_seen_active = True
        elapsed = time.perf_counter() - ctx.replay_time
        ctx.capture_at("replay", elapsed, CAPTURE_TARGETS)
        return False
    if not ctx.replay_seen_active:
        if time.perf_counter() - ctx.replay_time > ctx.duration + 2.0:
            record("重播真正开始播放", False, "宿主开始了重播，但没有进入播放状态")
            return True
        return False
    ctx.runs["replay"] = ctx.samples
    ctx.verify_end_state("replay", "重播")
    check_reveal(ctx, "重播", "replay")
    return True


def check_frame_budget(ctx, label, prefix, points):
    """不截图的专用阶段：动画帧的每帧耗时是否在预算内。"""
    samples = ctx.runs.get(prefix, [])
    frame_ms = [item["frame_ms"] for item in samples if item["frame_ms"] is not None]
    record(label + "逐帧记录了耗时", len(frame_ms) >= 10, str(len(frame_ms)) + " 帧")
    if not frame_ms:
        return
    budget = frame_budget_ms(points)
    info(label + "一次性准备（到达场 + 首帧）" + format(ctx.preroll_ms, ".1f") + " ms")
    record(
        label + "入场期间每帧 ≤ " + format(budget, ".0f") + " ms",
        max(frame_ms) <= budget,
        "最大 "
        + format(max(frame_ms), ".1f")
        + " ms，中位 "
        + format(float(np.median(frame_ms)), ".1f")
        + " ms（"
        + str(points)
        + " 粒子，"
        + str(len(frame_ms))
        + " 帧，不含一次性准备）",
    )


def stage_perf(ctx, points, duration):
    """按给定粒子数重播一次，全程不截图，只记录每帧耗时。"""
    key = "perf" + str(points)
    label = "性能测量（" + str(points) + " 粒子）"
    state = ctx.perf.setdefault(
        key, {"requested": False, "begin": 0, "time": 0.0, "seen": False}
    )
    session = ctx.session
    if not state["requested"]:
        state["requested"] = True
        ctx.plugin.restore_settings({"duration": duration, "points": points, "spread": 1.9})
        ctx.duration = float(ctx.plugin.volume_intro_duration())
        state["begin"] = ctx.begin_calls
        state["time"] = time.perf_counter()
        started = session.replay_volume_intro()
        record(
            label + "开始播放",
            bool(started),
            "声明时长 "
            + str(ctx.duration)
            + " 秒，"
            + str(ctx.plugin.volume_intro_point_count())
            + " 粒子",
        )
        return not started
    if ctx.begin_calls <= state["begin"]:
        record(label + "开始播放", False, "宿主没有开始新的入场")
        return True
    if session.intro_active:
        state["seen"] = True
        return False
    if not state["seen"]:
        if time.perf_counter() - state["time"] > ctx.duration + 2.0:
            record(label + "真正开始播放", False, "宿主开始了重播，但没有进入播放状态")
            return True
        return False
    ctx.runs[key] = ctx.samples
    check_frame_budget(ctx, label, key, points)
    return True


def stage_cancel(ctx):
    """再播一次，然后在三维视图里触发交互：动画必须立即让位。"""
    session = ctx.session
    if not ctx.cancel_requested:
        ctx.cancel_requested = True
        ctx.plugin.restore_settings({"duration": 6.0, "points": 20000})
        ctx.duration = float(ctx.plugin.volume_intro_duration())
        ctx.cancel_time = time.perf_counter()
        started = session.replay_volume_intro()
        record("为交互取消再播一次", bool(started), "")
        return not started
    if not ctx.cancel_fired:
        if not session.intro_active:
            return False
        if time.perf_counter() - ctx.cancel_time < 0.5:
            return False
        ctx.cancel_fired = True
        fired, how = invoke_interaction(ctx.window)
        record("在三维视图里触发交互事件", fired, how)
        ctx.cancel_fired_at = time.perf_counter()
        return False
    if session.intro_active:
        return False
    elapsed = time.perf_counter() - ctx.cancel_fired_at
    record("交互后立即跳过动画", elapsed < 1.0, "用时 " + format(elapsed, ".3f") + " 秒")
    ctx.runs["cancel"] = ctx.samples
    ctx.verify_end_state("cancel", "交互取消")
    return True


def stage_report(ctx):
    after = data_checksum(ctx.window)
    record(
        "最后一次入场前后原始强度逐位不变",
        bool(ctx.run_checksum) and after == ctx.run_checksum,
        "sha1 " + str(ctx.run_checksum)[:12] + " -> " + str(after)[:12],
    )
    return True


STAGES = {
    "load": stage_load,
    "auto": stage_auto,
    "rerender": stage_rerender,
    "frame": stage_frame,
    "auto_signal": stage_auto_signal,
    "settings": stage_settings,
    "replay": stage_replay,
    "combo_nan": lambda ctx: stage_combo(
        ctx, "combo_nan", "NaN 掩码网格", setup_nan, evidence_nan, teardown_nan
    ),
    "combo_clip": lambda ctx: stage_combo(
        ctx, "combo_clip", "裁剪平面", setup_clip, evidence_clip, teardown_clip
    ),
    "combo_lock": lambda ctx: stage_combo(
        ctx, "combo_lock", "色带锁定", setup_lock, evidence_lock, teardown_lock
    ),
    "combo_enhance": lambda ctx: stage_combo(
        ctx, "combo_enhance", "局部增强", setup_enhance, evidence_enhance, teardown_enhance
    ),
    "combo_all": lambda ctx: stage_combo(
        ctx, "combo_all", "四项同时", setup_all, evidence_all, teardown_all
    ),
    "perf60": lambda ctx: stage_perf(ctx, 60000, 2.2),
    "perf200": lambda ctx: stage_perf(ctx, 200000, 4.0),
    "cancel": stage_cancel,
    "report": stage_report,
}


def write_report(ctx):
    payload = {
        "data": str(ctx.args.data),
        "host_version": APP_VERSION,
        "host_version_pinned": bool(ctx.pinned),
        "pinned_note": (
            "插件声明的最低宿主版本高于当前 APP_VERSION；本次按声明版本加载扩展管理器，"
            "属于开发期验收，不代表发布版本已验收。"
            if ctx.pinned
            else ""
        ),
        "plugin": PLUGIN_ID,
        "plugin_manifest": manifest_payload(),
        "data_facts": {
            "file": str(ctx.args.data),
            "note": "计划里的 WSe2_step.npz（150×150×200×25）与本次实际使用的数据不是同一份；"
            "脚本在第 0 帧没有信号时切到非零体素最多的帧。",
            "signal_frame": ctx.signal_frame,
            "signal_frames": int(sum(1 for value in ctx.signal_counts if value)),
            "total_frames": len(ctx.signal_counts),
            "signal_counts": list(ctx.signal_counts),
            "auto_frame_empty": bool(ctx.auto_frame_empty),
        },
        "thresholds": {
            "sync_tolerance": SYNC_TOLERANCE,
            "step_tolerance": STEP_TOLERANCE,
            "monotone_tolerance": MONOTONE_TOLERANCE,
            "converge_tolerance": CONVERGE_TOLERANCE,
            "frame_budget_ms": {"60000": 60.0, "200000": 80.0},
            "perf_points": [60000, 200000],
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
    """逐帧记录揭示进度、在场粒子数与每帧耗时；不改变宿主行为。"""
    from bandscope.rendering.volume_intro import VolumeIntroOverlay

    original_show = VolumeIntroOverlay.show

    def _show(self, positions, rgba, **kwargs):
        ctx.last_alive = int(np.asarray(positions).shape[0])
        return original_show(self, positions, rgba, **kwargs)

    VolumeIntroOverlay.show = _show

    original_tick = session._tick_volume_intro

    def _tick(*args, **kwargs):
        run = session._intro
        original_tick(*args, **kwargs)
        if run is None or session._intro is not run:
            return
        stats = session.intro_reveal_stats() or {}
        frame_ms = run.frame_ms[-1] if run.frame_ms else None
        # 预演帧（绑定到达场并画第一帧）时动画时钟还没开始走。
        preroll = run.started_at is None
        if preroll:
            progress = 0.0
        else:
            progress = min(1.0, max(0.0, (time.perf_counter() - run.started_at) / run.duration))
        ctx.samples.append(
            {
                "progress": round(float(progress), 4),
                "revealed": stats.get("revealed_fraction"),
                "alive": int(ctx.last_alive),
                "total": int(run.source.point_count),
                "frame_ms": None if frame_ms is None else round(float(frame_ms), 2),
                "preroll": bool(preroll),
                "visible_voxels": stats.get("visible_voxels"),
                "landing_gain": stats.get("landing_gain"),
            }
        )
        ctx.last_alive = 0

    session._tick_volume_intro = _tick

    # 自动入场的闪屏取证：新体数据接进管线之后、入场启动结束之前，宿主不得出图。
    window = ctx.window
    volume_session = getattr(window, "volume_session", None)
    plotter = getattr(window, "plotter", None)
    if volume_session is not None and plotter is not None:
        original_volume_render = volume_session.render

        def _volume_render(*args, **kwargs):
            ctx.load_window_open = bool(
                window.__dict__.get("_pending_volume_intro", False)
            )
            return original_volume_render(*args, **kwargs)

        volume_session.render = _volume_render

        original_maybe_start = window._maybe_start_volume_intro

        def _maybe_start(*args, **kwargs):
            try:
                return original_maybe_start(*args, **kwargs)
            finally:
                ctx.load_window_open = False

        window._maybe_start_volume_intro = _maybe_start

        original_plot_render = plotter.render

        def _plot_render(*args, **kwargs):
            if (
                ctx.load_window_open
                and getattr(volume_session, "_reveal", None) is None
            ):
                ctx.pre_intro_renders += 1
            return original_plot_render(*args, **kwargs)

        plotter.render = _plot_render


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path, help="输入 NPZ 文件")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / ".local" / "outputs" / "volume-intro",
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

    messages = []
    window._show_message = lambda title, text, *a, **k: messages.append((title, text))

    ctx = Context(
        window=window,
        args=args,
        app=app,
        pinned=pinned,
        archive=archive,
    )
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
    ctx.duration = float(ctx.plugin.volume_intro_duration())
    record(
        "插件声明点数与时长",
        True,
        str(ctx.plugin.volume_intro_point_count()) + " 点 / " + str(ctx.duration) + " 秒",
    )

    install_hooks(ctx, session)

    original_begin = session.begin_volume_intro

    def _begin(plugin_id=""):
        ctx.begin_calls += 1
        ctx.begin_time = time.perf_counter()
        ctx.samples = []
        ctx.last_alive = 0
        ctx.wiring_before = volume_wiring(ctx.window)
        ctx.preroll_ms = 0.0
        # 入场开始前屏幕上是什么：只读现有帧缓冲，不触发渲染。
        ctx.begin_pixels = framebuffer_pixels(ctx.window.plotter)
        ctx.begin_luminance = framebuffer_luminance(ctx.window.plotter)
        ctx.run_checksum = data_checksum(ctx.window)
        started = original_begin(plugin_id)
        run = session._intro
        if started and run is not None:
            ctx.preroll_ms = float(getattr(run, "preroll_ms", 0.0))
        return started

    session.begin_volume_intro = _begin

    ctx.stage = "load"
    ctx.stage_started = time.perf_counter()
    QTimer.singleShot(300, ctx.tick)
    QTimer.singleShot(TOTAL_TIMEOUT_MS, lambda: ctx.finish(2))
    code = app.exec_()
    return int(code or ctx.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
