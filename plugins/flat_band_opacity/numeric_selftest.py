# -*- coding: utf-8 -*-
"""flat_band_opacity 数值自测入口（tests/selftest.json schema=1）。"""
from __future__ import annotations

import numpy as np

from effect import FlatBand, multiplier_for


def run(inputs, params):
    energy = np.asarray(inputs["energy"], dtype=np.float64)
    background = float(params.get("background", 0.2))
    bands = []
    for item in params.get("bands") or []:
        band = FlatBand()
        band.enabled = bool(item.get("enabled", True))
        band.center = item.get("center")
        band.fwhm = item.get("fwhm")
        band.gain = float(item.get("gain", 0.8))
        bands.append(band)
    result = multiplier_for(bands, energy, background)
    if result is None:
        result = np.zeros_like(energy, dtype=np.float64)
    return {"multiplier": np.asarray(result, dtype=np.float64)}
