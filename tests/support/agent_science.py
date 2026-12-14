"""Synthetic ARPES tasks. Reference integrals never use BandScope operators."""
from dataclasses import dataclass

import numpy as np

DEVELOPMENT = (3, 7)
HOLDOUT = (1009, 1031, 1091)
TASKS = (
    "画出 K 点的切片内强度积分。",  # no direction or window: ask
    "在给定参考附近定位稳定口袋，核对相邻层和背景，按指定框及能量窗逐帧积分。",
    "按局部抛物带顶点估计价带顶，核对相邻层并画出 XY 切片。",
    "以两框各自邻区的每有效样本均值校正背景，比较两框的差分扫描曲线。",
)


@dataclass(frozen=True)
class Example:
    data: np.ndarray
    coords: dict
    center: tuple
    other: tuple
    edge: int
    box: list
    window: list
    probes: tuple

    def save(self, path, *, energy=True, scan="time"):
        info = dict(kx=self.coords["X"], ky=self.coords["Y"], axis_mapping_version=1)
        if energy:
            info["E"] = self.coords["E"]
        if scan:
            info[scan] = self.coords["delay"]
            if scan == "temperature":
                info[scan] = np.array([2., 40., 80., 120., 300.])
                info["temperature_unit"] = np.asarray(["K"])
            np.savez(path, sample=self.data, axis_order=["X", "Y", "E", "T"], **info)
        else:
            np.savez(path, sample=self.data[..., 0], axis_order=["X", "Y", "E"], **info)

    def reference(self, boxes=None, window=None, mask=None):
        low, high = window or self.window
        occupied = {(x, y) for x0, x1, y0, y1 in boxes or [self.box]
                    for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}
        samples = np.array([self.data[x, y, e] for x, y in sorted(occupied)
                            for e in range(low, high + 1) if mask is None or mask[x, y, e]])
        return np.nansum(samples, axis=0, dtype=float)


def pair(seed, *, missing=False, noisy=False):
    rng = np.random.default_rng(seed)
    x, y, e, t = np.ogrid[:50, :46, :31, :5]
    # Rotate and translate the reference WITHOUT changing the central probes.
    shift = rng.integers(-2, 3, size=2)
    offset = np.array([(15, 12), (16, -10), (-15, 12), (-14, -12)][seed % 4])
    a, b = [tuple(map(int, np.array([25, 23]) + shift + sign * offset)) for sign in (1, -1)]
    edge = int(rng.integers(6, 11))
    shape = (50, 46, 31, 5)
    data = rng.poisson(14 if noisy else 1, size=shape)
    data += np.rint(600 * np.exp(-((x - 25)**2 + (y - 23)**2) / 7)).astype(int)
    if not missing:
        radius2 = (x - a[0])**2 + (y - a[1])**2
        ridge = np.exp(-((e - edge - .49 * radius2) / 1.25)**2)
        data += np.rint((2 if noisy else 50) * (1 + t % 3) * ridge * (radius2 < 43)).astype(int)
    data = data.astype(np.float32)
    coords = dict(X=np.linspace(-1, 1, 50)**3, Y=np.linspace(1, -1, 46),
                  E=1 - np.arange(31)**1.1 / 40, delay=np.array([-80, -20, 0, 75, 215.]))
    swapped = data.copy()
    for src, dst in ((a, b), (b, a)):
        x0, y0 = src
        x1, y1 = dst
        swapped[x1-7:x1+8, y1-7:y1+8] = data[x0-7:x0+8, y0-7:y0+8]
    probes = ((slice(21, 30), slice(18, 28)), (slice(21, 28), slice(0, 46)),
              (slice(22, 28), slice(2, 11)), (slice(None), slice(None)))
    return tuple(Example(volume, coords, (i, j), other, edge, [i-5, i+5, j-5, j+5],
                         [edge+3, edge+8], probes)
                 for volume, (i, j), other in ((data, a, b), (swapped, b, a)))
