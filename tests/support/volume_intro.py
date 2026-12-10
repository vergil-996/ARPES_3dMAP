# -*- coding: utf-8 -*-
"""入场叠加层的测试支撑：真实体渲染会话、叠加层替身、交互器与时钟。

体渲染会话用真实的 :class:`VolumeRenderSession`（离屏 plotter，只建场景、不绘制
像素）：抽样、协议校验、帧循环、逐体素揭示与收尾都走生产实现，只有 OpenGL 绘制
与叠加层被替换，所以不需要显卡，也不依赖本机实验文件。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np
import pyvista as pv

from bandscope.rendering.render_core import VolumeRenderSession, VolumeReveal

#: 与体渲染一致的显示映射：强度 0~1 直接映射到色带两端（纯函数测试用）。
LEVEL_INFO = {
    "black_value": 0.0,
    "white_value": 1.0,
    "gamma_power": 1.0,
    "colormap_start": 0.0,
    "colormap_end": 1.0,
    "data_min": 0.0,
    "data_max": 1.0,
}

#: 体渲染会话的默认色阶参数（黑 0% / 灰 50% / 白 100%）。
LEVELS = (0, 50, 100)


def synthetic_volume(shape=(24, 24, 30)) -> np.ndarray:
    """带一条亮柱的合成体数据：既有背景也有明显高于背景的能带。"""
    rng = np.random.default_rng(5)
    data = (rng.random(shape) * 0.4).astype(np.float32)
    data[shape[0] // 2, shape[1] // 2, :] = 1.0
    return data


def make_volume_session(
    data=None,
    *,
    shape=(24, 24, 30),
    levels=LEVELS,
    opac_mode="linear",
    **kwargs,
):
    """建一个真实的体渲染会话；返回 ``(会话, plotter)``，用完要 ``plotter.close()``。"""
    plotter = pv.Plotter(off_screen=True, window_size=(64, 64))
    session = VolumeRenderSession(plotter)
    try:
        session.render(
            synthetic_volume(shape) if data is None else data,
            levels,
            opac_mode,
            show_axes=False,
            render=False,
            **kwargs,
        )
    except Exception:
        plotter.close()
        raise
    return session, plotter


class RecordingReveal(VolumeReveal):
    """记下绑定时的到达场与每次推进后的逐体素不透明度，供揭示断言使用。

    把 `bandscope.rendering.render_core.VolumeReveal` 换成它，宿主的入场路径不变。
    """

    #: 设为 list 时记录每次 advance 的 (进度, 不透明度副本)。
    log = None
    #: 本次用例建出来的全部揭示通道。
    created = None

    def __init__(self, session, *, width):
        super().__init__(session, width=width)
        self.record = {}
        if type(self).created is not None:
            type(self).created.append(self)

    def bind(self, order, arrival, baseline):
        self.record["baseline"] = np.array(baseline, dtype=np.float32, copy=True)
        self.record["order"] = np.array(order, dtype=np.int64, copy=True)
        self.record["arrival"] = np.array(arrival, dtype=np.float32, copy=True)
        super().bind(order, arrival, baseline)

    def set_morph(self, outgoing, incoming, **kwargs):
        started = super().set_morph(outgoing, incoming, **kwargs)
        if started:
            self.record["morph"] = {
                "outgoing": np.array(outgoing, dtype=np.float32, copy=True),
                "incoming": np.array(incoming, dtype=np.float32, copy=True),
                "window": tuple(kwargs.get("window", (0.0, 1.0))),
            }
        return started

    def advance(self, progress):
        super().advance(progress)
        log = type(self).log
        if log is not None and self.active:
            log.append((float(progress), self.alpha()))


class FakeOverlay:
    """记录每一帧的叠加层替身；`delay` 用来模拟绘制很慢的机器。

    支持与生产叠加层相同的 ``name`` 命名槽：``frames`` 仍记录全部帧，``slots`` 按槽
    分开保存，双向过渡的退场与吸回粒子因此可以分别断言、互不覆盖。
    """

    def __init__(self, delay=0.0):
        self.delay = float(delay)
        self.frames = []
        self.cleared = 0
        self.active = False
        self.last_positions = None
        self.last_rgba = None
        #: 命名槽 → 该槽的帧、最近一帧的位置 / 颜色。``None`` 是默认槽。
        self.slots = {}

    def _slot(self, name):
        key = None if name is None else str(name)
        slot = self.slots.get(key)
        if slot is None:
            slot = {"frames": [], "last_positions": None, "last_rgba": None}
            self.slots[key] = slot
        return slot

    def frames_for(self, name=None):
        """某个命名槽收到的帧（默认槽传 None）。"""
        slot = self.slots.get(None if name is None else str(name))
        return list(slot["frames"]) if slot is not None else []

    def show(
        self,
        positions,
        rgba,
        *,
        opacity=1.0,
        size=1.0,
        shape="cube",
        render=True,
        total=None,
        name=None,
    ):
        if self.delay:
            time.sleep(self.delay)
        points = np.asarray(positions, dtype=np.float32)
        colors = np.asarray(rgba, dtype=np.float32)
        frame = {
            "count": int(points.shape[0]),
            "rgba": int(colors.shape[0]),
            "opacity": float(opacity),
            "size": float(size),
            "shape": str(shape),
            "total": None if total is None else int(total),
            "name": None if name is None else str(name),
        }
        self.frames.append(frame)
        slot = self._slot(name)
        slot["frames"].append(frame)
        slot["last_positions"] = np.array(points, copy=True)
        slot["last_rgba"] = np.array(colors, copy=True)
        self.last_positions = np.array(points, copy=True)
        self.last_rgba = np.array(colors, copy=True)
        self.active = True

    def clear(self, *, render=False, name=None):
        self.cleared += 1
        if name is None:
            self.slots.clear()
            self.active = False
            return
        self.slots.pop(str(name), None)
        self.active = bool(self.slots)


class FakeIren:
    """记录观察者的交互器替身。"""

    def __init__(self):
        self.observers = {}
        self._next = 1

    def add_observer(self, event, callback):
        tag = self._next
        self._next += 1
        self.observers[tag] = (event, callback)
        return tag

    def remove_observer(self, tag):
        self.observers.pop(tag, None)


class FakePlotter:
    """多视图测试用的画布替身：交互器可观察、渲染次数可计数。"""

    def __init__(self):
        self.iren = FakeIren()
        self.rendered = 0
        self.renderer = SimpleNamespace(ResetCameraClippingRange=lambda: None)

    def render(self):
        self.rendered += 1


class FakeViewSurfaces:
    """渲染面替身：只提供 ``PluginSession`` 会读取的字段。"""

    def __init__(self, view_id, volume_session=None):
        self.view_id = view_id
        self.volume_session = volume_session
        self.plotter = FakePlotter()
        self.intro_overlay = None
        self.last_3d_spec = None
        self.canvas_tool_overlay = None


def attach_multiview(window, *surfaces):
    """把窗口桩改成「多视图」：活动渲染面可在给定几套之间切换。"""
    if not surfaces:
        return window

    def switch(surface):
        window.active_surfaces = surface
        window.plotter = surface.plotter
        window.volume_session = surface.volume_session
        return surface

    window.switch_view = switch
    window.active_surfaces = surfaces[0]
    window.plotter = surfaces[0].plotter
    window.volume_session = surfaces[0].volume_session
    window.left_display_stack = SimpleNamespace(currentWidget=lambda: window.plotter)
    return window


class FakeClock:
    """可控时钟：入场进度按真实流逝时间算，测试里用手动推进代替等待。"""

    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def make_window(volume_session, *, view_3d=True):
    """只提供宿主会话真正读取的属性的桩窗口。"""

    class _Spec:
        page_id = "home"
        title = "原始视图"
        page_kind = "home"

        def __init__(self):
            self.params = {}

    spec = _Spec()
    plotter = SimpleNamespace(iren=FakeIren())
    window = SimpleNamespace(
        core=SimpleNamespace(
            coords={"E": np.linspace(-1.0, 1.0, volume_session.shape[2])},
            coord_sources={"E": "file"},
            coord_units={"E": "eV"},
        ),
        left_workspace=SimpleNamespace(current_spec=lambda: spec, home_spec=lambda: spec),
        timeline_bar=SimpleNamespace(
            slider_time=SimpleNamespace(value=lambda: 0),
            switch_flip=SimpleNamespace(isChecked=lambda: False),
        ),
        toast_manager=None,
        volume_session=volume_session,
        plotter=plotter,
        left_display_stack=SimpleNamespace(
            currentWidget=lambda: plotter if view_3d else object()
        ),
        page_render=SimpleNamespace(get_selected_cmap=lambda: "magma"),
    )
    window._current_delay_text = lambda index: str(index)
    window.request_refresh = lambda *args, **kwargs: None
    return window


__all__ = [
    "LEVELS",
    "LEVEL_INFO",
    "FakeClock",
    "FakeIren",
    "FakeOverlay",
    "FakePlotter",
    "FakeViewSurfaces",
    "RecordingReveal",
    "attach_multiview",
    "make_volume_session",
    "make_window",
    "synthetic_volume",
]
