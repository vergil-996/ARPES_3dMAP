# -*- coding: utf-8 -*-
"""voxel_swarm_intro 数值自测入口（tests/selftest.json schema=1）。"""
from __future__ import annotations

import numpy as np

import swarm as swarm_module


def run(inputs, params):
    targets = np.asarray(inputs["targets"], dtype=np.float32)
    weights = np.asarray(inputs["weights"], dtype=np.float32).reshape(-1)
    source = swarm_module.SwarmSource(
        plugin_id="voxel_swarm_intro",
        source_token="selftest-token",
        shape=(8, 8, 8),
        spacing=(1.0, 1.0, 1.0),
        origin=(0.0, 0.0, 0.0),
        targets=targets,
        weights=weights,
    )
    state_params = swarm_module.SwarmParams.from_state(
        {
            "seed": int(params.get("seed", 7)),
            "points": int(targets.shape[0]),
            "duration": 1.0,
            "magnet": 2.4,
            "swirl": 0.6,
            "spread": 1.7,
            "size": 1.0,
        }
    )
    state = swarm_module.build_swarm(source, state_params)
    frame = swarm_module.swarm_frame(state, float(params.get("progress", 0.0)))
    return {
        "positions": np.asarray(frame.positions, dtype=np.float64),
        "scalars": np.asarray(frame.scalars, dtype=np.float64),
        "landing": np.asarray(frame.landing, dtype=np.float64),
    }
