"""Bilinear XY rotation on a fixed grid, with energy as the batch dimension."""
from functools import lru_cache

import numpy as np
from scipy.sparse import csr_matrix
from scipy.special import cosdg, sindg


@lru_cache(maxsize=3)
def _weights(nx, ny, angle, xs, ys):
    # Match scipy.ndimage.rotate(axes=(0, 1), reshape=False, order=1).
    c, s = cosdg(angle), sindg(angle)
    center = (np.array([nx, ny]) - 1) / 2
    offset = center - np.array([[c, s], [-s, c]]) @ center
    x = np.arange(*xs)[:, None]
    y = np.arange(*ys)[None, :]
    u = (c * x + s * y + offset[0]).ravel()
    v = (-s * x + c * y + offset[1]).ravel()
    valid = (u >= 0) & (u <= nx - 1) & (v >= 0) & (v <= ny - 1)
    # Empty rows give constant zero outside the source, even for NaN data.
    ptr = np.empty(valid.size + 1, dtype=np.int32)
    ptr[0] = 0
    np.cumsum(valid, out=ptr[1:])
    ptr *= 4
    u, v = u[valid], v[valid]
    i, j = u.astype(np.int32), v.astype(np.int32)
    du, dv = u - i, v - j
    a, b = i * ny, np.minimum(i + 1, nx - 1) * ny
    k = np.minimum(j + 1, ny - 1)
    indices = np.column_stack((a + j, a + k, b + j, b + k))
    weights = np.column_stack(((1-du)*(1-dv), (1-du)*dv, du*(1-dv), du*dv))
    return csr_matrix((weights.astype(np.float32).ravel(), indices.ravel(), ptr),
                      shape=(valid.size, nx * ny)), (x.size, y.size)


def rotate_volume_xy(volume, angle, *, region=None):
    """Sample an optional output slab without changing the rotation center."""
    source = np.asarray(volume)
    angle = float(angle or 0.0)
    if source.ndim != 3 or abs(angle) < 1e-6:
        return np.asarray(source if region is None else source[region], dtype=np.float32)
    nx, ny, _ = source.shape
    x, y, e = region or (slice(None),) * 3
    matrix, shape = _weights(nx, ny, angle, x.indices(nx), y.indices(ny))
    spectra = np.ascontiguousarray(source[:, :, e], dtype=np.float32)
    ne = spectra.shape[2]
    return (matrix @ spectra.reshape(nx * ny, ne)).reshape(*shape, ne)
