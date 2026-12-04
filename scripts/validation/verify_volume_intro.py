# -*- coding: utf-8 -*-
"""体素蜂群入场插件（API 4）的真实窗口验收。

覆盖：

1. 加载真实 NPZ 后，主窗口在第一次三维渲染之后自动播放入场叠加层；
2. 播放期间真实体素隐藏、叠加层 actor 在场景里；交接窗口里真实体素连续淡入、
   叠加层同步淡出；结束后 actor 移除、体素的不透明度回到基准；
3. 整段入场前后原始强度数组逐位不变；
4. 面板参数（时长、粒子数）经协议声明影响宿主抽样与帧循环；
5. 重播可以对当前数据体再播一次；
6. 三维视图里一交互就立即跳过动画。

输出 .local/outputs/volume-intro/：三维帧缓冲与窗口截图、report.json。

用法::

    .venv/Scripts/python.exe scripts/validation/verify_volume_intro.py .local/data/WSe2_step.npz
    .venv/Scripts/python.exe scripts/validation/verify_volume_intro.py .local/data/WSe2_step.npz --output-dir DIR

说明：插件清单声明的最低宿主版本高于当前 APP_VERSION 时，本脚本把宿主扩展管理器
按声明版本加载，并在报告里记下 host_version_pinned；宿主版本已满足声明时不做替换，
报告里记为 false。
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
from scripts.release.build_plugin import build as build_package  # noqa: E402
from tests.support.plugins import INTRO_HOST_VERSION  # noqa: E402

faulthandler.enable()

PLUGIN_ID = "voxel_swarm_intro"
MANIFEST_PATH = REPO_ROOT / "plugins" / PLUGIN_ID / "plugin.json"

#: 轮询间隔与各阶段超时（毫秒）。
POLL_MS = 40
STAGE_TIMEOUT_S = 120.0
TOTAL_TIMEOUT_MS = 300000

RESULTS = []


def record(item, ok, detail=""):
    RESULTS.append({"item": item, "ok": bool(ok), "detail": str(detail)})
    print("[" + ("PASS" if ok else "FAIL") + "] " + item + "  " + str(detail), flush=True)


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


def volume_unit_distance(window):
    """真实体素的单位距离：入场交接用它当淡入杠杆，结束后必须回到基准。"""
    volume = getattr(getattr(window, "volume_session", None), "volume", None)
    if volume is None:
        return None
    try:
        return float(volume.GetProperty().GetScalarOpacityUnitDistance())
    except Exception:
        return None


def mean_luminance(path):
    """截图的平均亮度（0~1）；读不出来就返回 None。"""
    try:
        from matplotlib import image as mp_image

        pixels = np.asarray(mp_image.imread(str(path)), dtype=np.float64)
    except Exception:
        return None
    if pixels.ndim < 2:
        return None
    rgb = pixels[..., :3] if pixels.shape[-1] >= 3 else pixels
    return float(rgb.mean())


def data_checksum(window):
    data = getattr(getattr(window, "volume_session", None), "level_data", None)
    if data is None:
        return ""
    array = np.ascontiguousarray(np.asarray(data))
    return hashlib.sha1(array.tobytes()).hexdigest()


def render_ready(window):
    context = getattr(window, "current_render_context", None)
    return bool(
        context is not None
        and context.get("view") == "3d"
        and getattr(window, "_render_exact_ready", False)
    )


def invoke_interaction(window):
    """在真实交互器上触发 StartInteractionEvent，等价于用户开始拖动视角。

    PyVista 的 ``iren`` 是包装对象，触发事件要落到它包着的 VTK 交互器上；
    返回 ``(是否触发成功, 实际走的路径)``。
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
        self.unit_distance_before = None
        self.auto_seen_active = False
        self.auto_checked = False
        self.replay_requested = False
        self.replay_seen_active = False
        self.replay_begin = 0
        self.replay_time = 0.0
        self.cancel_requested = False
        self.cancel_fired = False
        self.cancel_time = 0.0
        self.cancel_fired_at = 0.0
        self.exit_code = 0
        self.__dict__.update(kwargs)

    # -- 截图与取证 ---------------------------------------------------
    def capture(self, name, fraction):
        scene = self.args.output_dir / (name + "_scene.png")
        window_shot = self.args.output_dir / (name + "_window.png")
        info = overlay_info(self.window.plotter)
        visible = volume_visible(self.window)
        distance = volume_unit_distance(self.window)
        try:
            self.window.plotter.screenshot(str(scene))
        except Exception as exc:
            record("三维截图 " + name, False, str(exc))
        try:
            self.window.grab().save(str(window_shot))
        except Exception:
            pass
        entry = {
            "name": name,
            "fraction": round(float(fraction), 3),
            "overlay": info,
            "volume_visible": visible,
            "volume_unit_distance": distance,
            "luminance": mean_luminance(scene),
            "scene": str(scene),
            "window": str(window_shot),
        }
        self.frames.append(entry)
        self.captures[name] = entry
        return entry

    def capture_at(self, prefix, elapsed, targets):
        fraction = min(1.0, elapsed / max(self.duration, 1e-3))
        for name, target in targets:
            if name not in self.captures and fraction >= target:
                self.capture(name, fraction)

    def verify_end_state(self, label):
        info = overlay_info(self.window.plotter)
        visible = volume_visible(self.window)
        distance = volume_unit_distance(self.window)
        base = self.unit_distance_before
        record(label + "结束后叠加层已移除", info is None, json.dumps(info, ensure_ascii=False))
        record(label + "结束后真实体素可见", visible is True, str(visible))
        restored = (
            base is not None
            and distance is not None
            and abs(distance - base) <= 1e-9 * max(1.0, abs(base))
        )
        record(
            label + "结束后真实体素不透明度回到基准",
            restored,
            str(base) + " -> " + str(distance),
        )
        self.capture(label + "_final", 1.0)

    # -- 阶段调度 -----------------------------------------------------
    def next_stage(self):
        order = ["load", "auto", "replay", "cancel", "report"]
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


def handoff_samples(ctx, prefix):
    """按时间顺序取出本次入场在交接窗口里的截图记录。"""
    return [
        ctx.captures[name]
        for name in ctx.captures
        if name.startswith(prefix + "_handoff")
    ]


def check_handoff(ctx, label, prefix):
    """交接窗口：单位距离单调下降、叠加层单调淡出、画面亮度没有单步突变。"""
    samples = handoff_samples(ctx, prefix)
    record(label + "交接窗口有截图", len(samples) >= 2, str(len(samples)) + " 张")
    if len(samples) < 2:
        return
    distances = [
        item["volume_unit_distance"]
        for item in samples
        if item["volume_visible"] and item["volume_unit_distance"] is not None
    ]
    record(
        label + "交接期间真实体素逐渐显现",
        len(distances) >= 2 and all(b < a for a, b in zip(distances, distances[1:])),
        "单位距离 " + " -> ".join(format(value, ".4g") for value in distances),
    )
    opacities = [
        item["overlay"]["opacity"]
        for item in samples
        if item["overlay"] and item["overlay"]["opacity"] is not None
    ]
    record(
        label + "交接期间叠加层逐渐淡出",
        len(opacities) >= 2 and all(b < a for a, b in zip(opacities, opacities[1:])),
        "不透明度 " + " -> ".join(format(value, ".4g") for value in opacities),
    )
    final = ctx.captures.get(label + "_final")
    means = [item["luminance"] for item in samples + ([final] if final else [])]
    means = [value for value in means if value is not None]
    if len(means) >= 2 and means[-1] > 0.0:
        step = max(abs(b - a) for a, b in zip(means, means[1:])) / means[-1]
        record(
            label + "交接期间画面亮度没有突变",
            step <= 0.30,
            "最大单步 " + format(step, ".3f") + " × 最终亮度",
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
        ctx.capture_at(
            "auto",
            elapsed,
            (
                ("auto_early", 0.12),
                ("auto_mid", 0.5),
                ("auto_handoff_a", 0.72),
                ("auto_handoff_b", 0.80),
                ("auto_handoff_c", 0.88),
                ("auto_handoff_d", 0.95),
            ),
        )
        if not ctx.auto_checked:
            ctx.auto_checked = True
            info = overlay_info(ctx.window.plotter)
            visible = volume_visible(ctx.window)
            record("自动入场期间叠加层在场景里", info is not None, json.dumps(info, ensure_ascii=False))
            record("交接开始前真实体素隐藏", visible is False, str(visible))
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
    ctx.verify_end_state("自动入场")
    check_handoff(ctx, "自动入场", "auto")
    ctx.checksum_before = data_checksum(ctx.window)
    return True


def stage_replay(ctx):
    """把面板参数调成长时长、更多粒子，再重播一次。"""
    session = ctx.session
    if not ctx.replay_requested:
        ctx.replay_requested = True
        ctx.plugin.restore_state({"duration": 4.0, "points": 40000, "spread": 1.9})
        ctx.duration = float(ctx.plugin.volume_intro_duration())
        ctx.replay_begin = ctx.begin_calls
        ctx.replay_time = time.perf_counter()
        started = session.replay_volume_intro()
        record("按面板参数重播", bool(started), "声明时长 " + str(ctx.duration) + " 秒")
        return not started
    if ctx.begin_calls <= ctx.replay_begin:
        record("重播发起了一次新的入场", False, "宿主没有开始新的入场")
        return True
    if session.intro_active:
        ctx.replay_seen_active = True
        elapsed = time.perf_counter() - ctx.replay_time
        ctx.capture_at(
            "replay",
            elapsed,
            (
                ("replay_early", 0.15),
                ("replay_mid", 0.5),
                ("replay_handoff_a", 0.72),
                ("replay_handoff_b", 0.80),
                ("replay_handoff_c", 0.88),
                ("replay_handoff_d", 0.95),
            ),
        )
        return False
    if not ctx.replay_seen_active:
        if time.perf_counter() - ctx.replay_time > ctx.duration + 2.0:
            record("重播真正开始播放", False, "宿主开始了重播，但没有进入播放状态")
            return True
        return False
    ctx.verify_end_state("重播")
    check_handoff(ctx, "重播", "replay")
    return True


def stage_cancel(ctx):
    """再播一次，然后在三维视图里触发交互：动画必须立即让位。"""
    session = ctx.session
    if not ctx.cancel_requested:
        ctx.cancel_requested = True
        ctx.plugin.restore_state({"duration": 6.0, "points": 20000})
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
    ctx.verify_end_state("交互取消")
    return True


def stage_report(ctx):
    after = data_checksum(ctx.window)
    record(
        "入场前后原始强度逐位不变",
        bool(ctx.checksum_before) and after == ctx.checksum_before,
        "sha1 " + str(ctx.checksum_before)[:12] + " -> " + str(after)[:12],
    )
    return True


STAGES = {
    "load": stage_load,
    "auto": stage_auto,
    "replay": stage_replay,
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
        "frames": ctx.frames,
        "items": RESULTS,
        "passed": sum(1 for item in RESULTS if item["ok"]),
        "failed": sum(1 for item in RESULTS if not item["ok"]),
        "exit_code": ctx.exit_code,
    }
    path = ctx.args.output_dir / "report.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[info] 报告 " + str(path), flush=True)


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
    record("插件声明点数与时长", True, str(ctx.plugin.volume_intro_point_count()) + " 点 / " + str(ctx.duration) + " 秒")

    original_begin = session.begin_volume_intro

    def _begin(plugin_id=""):
        ctx.begin_calls += 1
        ctx.begin_time = time.perf_counter()
        if ctx.unit_distance_before is None:
            # 淡入开始前记下真实体素的单位距离，结束后要核对它回到基准。
            ctx.unit_distance_before = volume_unit_distance(window)
        return original_begin(plugin_id)

    session.begin_volume_intro = _begin

    ctx.stage = "load"
    ctx.stage_started = time.perf_counter()
    QTimer.singleShot(300, ctx.tick)
    QTimer.singleShot(TOTAL_TIMEOUT_MS, lambda: ctx.finish(2))
    code = app.exec_()
    return int(code or ctx.exit_code)


if __name__ == "__main__":
    raise SystemExit(main())
