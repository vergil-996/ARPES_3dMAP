# -*- coding: utf-8 -*-
"""入场叠加层的测试替身：体渲染会话、叠加层、交互器与时钟。

这些替身让宿主会话与端到端流程在**没有 OpenGL** 的环境里也能跑真实代码路径：
抽样、协议校验、帧循环、可见性切换与收尾都由真实实现完成，只有 VTK 绘制被替换。
"""
from __future__ import annotations

import time
from types import SimpleNamespace

import numpy as np

#: 与体渲染一致的显示映射：强度 0~1 直接映射到色带两端。
LEVEL_INFO = {
    "black_value": 0.0,
    "white_value": 1.0,
    "gamma_power": 1.0,
    "colormap_start": 0.0,
    "colormap_end": 1.0,
    "data_min": 0.0,
    "data_max": 1.0,
}


def synthetic_volume(shape=(24, 24, 30)) -> np.ndarray:
    """带一条亮柱的合成体数据：既有背景也有明显高于背景的能带。"""
    rng = np.random.default_rng(5)
    data = (rng.random(shape) * 0.4).astype(np.float32)
    data[shape[0] // 2, shape[1] // 2, :] = 1.0
    return data


class FakeVolumeProperty:
    """体属性替身：只记录单位距离（入场交接用它当淡入杠杆）。"""

    def __init__(self, unit_distance=1.0):
        self.unit_distance = float(unit_distance)

    def GetScalarOpacityUnitDistance(self):
        return float(self.unit_distance)

    def SetScalarOpacityUnitDistance(self, value):
        self.unit_distance = float(value)


class FakeVolume:
    """记录可见性与单位距离的体渲染 actor。"""

    def __init__(self, unit_distance=1.0):
        self.visible = True
        self.property = FakeVolumeProperty(unit_distance)

    def SetVisibility(self, value):
        self.visible = bool(value)

    def GetVisibility(self):
        return bool(self.visible)

    def GetProperty(self):
        return self.property


class FakeVolumeSession:
    """宿主会话真正读取的那部分体渲染会话。"""

    def __init__(self, data, *, origin=(0.0, 0.0, 0.0), spacing=(1.0, 1.0, 1.0)):
        self.level_data = np.asarray(data, dtype=np.float32)
        self.shape = self.level_data.shape
        self.level_info = dict(LEVEL_INFO)
        self.rebuild_count = 0
        self.data_update_count = 0
        self.volume = FakeVolume()
        self.active = True
        self._origin = tuple(float(value) for value in origin)
        self._spacing = tuple(float(value) for value in spacing)

    def world_frame(self):
        return self._origin, self._spacing

    def domain(self):
        full = tuple(int(size) for size in self.shape)
        bounds = tuple(value for axis in range(3) for value in (0, full[axis] - 1))
        return full, bounds


class FakeOverlay:
    """记录每一帧的叠加层替身；`delay` 用来模拟绘制很慢的机器。"""

    def __init__(self, delay=0.0):
        self.delay = float(delay)
        self.frames = []
        self.cleared = 0

    def show(self, positions, rgba, *, opacity=1.0, size=1.0, shape="cube", render=True):
        if self.delay:
            time.sleep(self.delay)
        self.frames.append(
            {
                "count": int(np.asarray(positions).shape[0]),
                "rgba": int(np.asarray(rgba).shape[0]),
                "opacity": float(opacity),
                "size": float(size),
                "shape": str(shape),
            }
        )

    def clear(self, *, render=False):
        self.cleared += 1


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
    "LEVEL_INFO",
    "FakeClock",
    "FakeIren",
    "FakeOverlay",
    "FakeVolume",
    "FakeVolumeProperty",
    "FakeVolumeSession",
    "make_window",
    "synthetic_volume",
]
