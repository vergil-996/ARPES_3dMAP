# -*- coding: utf-8 -*-
"""integral_demo 数值自测入口（tests/selftest.json schema=1）。"""
from __future__ import annotations

import numpy as np

import analysis as demo_analysis


def run(inputs, params):
    data = np.asarray(inputs["data"], dtype=np.float64)
    axis = str(params.get("axis") or "x")
    totals = demo_analysis.integrate_along(data, axis)
    return {"curve": np.asarray(totals, dtype=np.float64)}
