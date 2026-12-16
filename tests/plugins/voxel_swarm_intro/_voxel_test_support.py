# -*- coding: utf-8 -*-
"""voxel_swarm_intro 2.0 测试支持：旧运动测试的数据类别名、宿主校验替身与假画布。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import numpy as np

from plugins.voxel_swarm_intro.swarm import SwarmPoints, SwarmSource

TRANSITION_KIND_ENTER = "enter"
TRANSITION_KIND_EXIT = "exit"
TRANSITION_KIND_MIGRATE_IN = "migrate_in"
TRANSITION_KIND_MIGRATE_OUT = "migrate_out"
MIGRATION_KINDS = (TRANSITION_KIND_MIGRATE_OUT, TRANSITION_KIND_MIGRATE_IN)


def validate_volume_intro_points(points):
    """对 SwarmPoints 做与 1.x 宿主同口径的静态校验（测试替身）。"""
    if not isinstance(points, SwarmPoints):
        raise ValueError("点集必须是 SwarmPoints。")
    positions = np.asarray(points.positions, dtype=np.float64)
    if positions.ndim != 2 or positions.shape[1] != 3:
        raise ValueError("positions 必须形如 (N, 3)。")
    if positions.size == 0 or not np.all(np.isfinite(positions)):
        raise ValueError("positions 不能为空且必须为有限值。")
    count = int(positions.shape[0])
    landing = np.asarray(points.landing, dtype=np.float64).reshape(-1)
    if landing.size != count or not np.all(np.isfinite(landing)):
        raise ValueError("landing 长度必须为 N 且全为有限值。")
    if points.scalars is not None:
        scalars = np.asarray(points.scalars, dtype=np.float64).reshape(-1)
        if scalars.size != count or not np.all(np.isfinite(scalars)):
            raise ValueError("scalars 长度必须为 N 且全为有限值。")
    if points.alpha is not None:
        alpha = np.asarray(points.alpha, dtype=np.float64).reshape(-1)
        if alpha.size != count or not np.all(np.isfinite(alpha)):
            raise ValueError("alpha 长度必须为 N 且全为有限值。")
        if np.any(alpha < 0.0) or np.any(alpha > 1.0):
            raise ValueError("alpha 必须在 0~1 之间。")
    if not np.isfinite(float(points.opacity)) or not np.isfinite(float(points.size)):
        raise ValueError("opacity/size 必须是有限值。")
    if float(points.size) <= 0.0:
        raise ValueError("size 必须为正。")
    if points.shape not in ("cube", "point"):
        raise ValueError("shape 必须是 cube 或 point。")
    return points


class FakeLayer:
    def __init__(self, view_id, layer_id, z_order):
        self.view_id = view_id
        self.layer_id = layer_id
        self.z_order = z_order
        self.items = []
        self.cleared = 0
        self.released = 0
        self.set_calls = 0

    def set_items(self, items):
        self.items = list(items)
        self.set_calls += 1

    def add(self, item):
        self.items.append(item)

    def remove(self, item_id):
        self.items = [item for item in self.items if getattr(item, "id", "") != item_id]

    def clear(self):
        self.items = []
        self.cleared += 1

    def items(self):
        return tuple(self.items)

    def release(self):
        self.released += 1


class FakeCanvas:
    def __init__(self):
        self.layers = {}
        self.acquired = []

    def acquire_overlay_layer(self, view_id, layer_id, *, z_order=50):
        key = (str(view_id), str(layer_id))
        layer = self.layers.get(key)
        if layer is None:
            layer = FakeLayer(str(view_id), str(layer_id), float(z_order))
            self.layers[key] = layer
        self.acquired.append((key, float(z_order)))
        return layer


class FakeWorkspace:
    def __init__(self, active_view_id="view-1"):
        self._active_view_id = active_view_id

    def active_view(self):
        return SimpleNamespace(view_id=self._active_view_id)


class FakeSettingsStore:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)

    def all(self):
        return dict(self.values)

    def clear(self):
        self.values.clear()


class FakeContext:
    def __init__(self, plugin_id="voxel_swarm_intro"):
        self.plugin_id = plugin_id
        self.instance_token = "selftest-token"
        self.logger = logging.getLogger("bandscope.tests.voxel_swarm_intro")
        self._store = FakeSettingsStore()
        self.settings_store = lambda: self._store


def make_runtime(*, canvas=None, workspace=None, ctx=None, params=None):
    from plugins.voxel_swarm_intro.entry import VoxelSwarmRuntime

    ctx = ctx or FakeContext()
    runtime = VoxelSwarmRuntime(
        ctx,
        shell=None,
        workspace=workspace if workspace is not None else FakeWorkspace(),
        canvas=canvas if canvas is not None else FakeCanvas(),
    )
    if params is not None:
        runtime.update_params(params)
    return runtime


def event_payload(view_id, token, *, targets, weights, **extra):
    payload = {
        "view_id": view_id,
        "source_token": token,
        "shape": [8, 8, 8],
        "spacing": [1.0, 1.0, 1.0],
        "origin": [0.0, 0.0, 0.0],
        "targets": np.asarray(targets, dtype=np.float32),
        "weights": np.asarray(weights, dtype=np.float32).reshape(-1),
    }
    payload.update(extra)
    return payload
