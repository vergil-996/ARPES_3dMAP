"""Colormaps that evaluate the display curve before palette quantization."""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from matplotlib import colormaps
from matplotlib.colors import Colormap, ListedColormap, to_rgba


def _normalize_rgba_tuple(value: Any) -> Optional[Tuple[float, float, float, float]]:
    if value is None:
        return None
    if isinstance(value, str):
        r, g, b, a = to_rgba(value)
        return (float(r), float(g), float(b), float(a))
    arr = np.asarray(value, dtype=np.float64).reshape(-1)
    if arr.size == 3:
        arr = np.concatenate([arr, [255.0 if np.max(arr) > 1.0 else 1.0]])
    if arr.size != 4 or not np.all(np.isfinite(arr)):
        raise ValueError("RGBA color must have 3 or 4 finite numeric components.")
    if np.max(arr) > 1.0:
        arr = arr / 255.0
    arr = np.clip(arr, 0.0, 1.0)
    return (float(arr[0]), float(arr[1]), float(arr[2]), float(arr[3]))


def _normalize_lut_array(lut: Any) -> np.ndarray:
    arr = np.asarray(lut, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[0] < 2 or arr.shape[1] not in (3, 4):
        raise ValueError("Colormap LUT must be an (N, 3) or (N, 4) array with N >= 2.")
    if not np.all(np.isfinite(arr)):
        raise ValueError("Colormap LUT must contain only finite values.")
    if np.max(arr) > 1.0:
        arr = arr / 255.0
    arr = np.clip(arr, 0.0, 1.0)
    if arr.shape[1] == 3:
        alpha = np.ones((arr.shape[0], 1), dtype=np.float64)
        arr = np.concatenate([arr, alpha], axis=1)
    return arr


@dataclass(frozen=True)
class ColormapSpec:
    """可序列化的具名色带定义（采样表 + 特殊值规则）。"""

    name: str
    lut: Tuple[Tuple[float, float, float, float], ...]
    under: Optional[Tuple[float, float, float, float]] = None
    over: Optional[Tuple[float, float, float, float]] = None
    bad: Optional[Tuple[float, float, float, float]] = None
    display_name: str = ""
    provider_plugin_id: str = ""
    version: str = "1.0"
    frozen_snapshot: bool = False

    def __post_init__(self) -> None:
        if not str(self.name or "").strip():
            raise ValueError("ColormapSpec.name must not be empty.")
        arr = _normalize_lut_array(self.lut)
        object.__setattr__(self, "name", str(self.name).strip())
        object.__setattr__(
            self,
            "lut",
            tuple(tuple(float(v) for v in row) for row in arr),
        )
        if self.under is not None:
            object.__setattr__(self, "under", _normalize_rgba_tuple(self.under))
        if self.over is not None:
            object.__setattr__(self, "over", _normalize_rgba_tuple(self.over))
        if self.bad is not None:
            object.__setattr__(self, "bad", _normalize_rgba_tuple(self.bad))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "name": self.name,
            "display_name": self.display_name or self.name,
            "provider_plugin_id": self.provider_plugin_id,
            "version": self.version,
            "lut": [list(row) for row in self.lut],
            "under": list(self.under) if self.under is not None else None,
            "over": list(self.over) if self.over is not None else None,
            "bad": list(self.bad) if self.bad is not None else None,
            "frozen_snapshot": bool(self.frozen_snapshot),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, frozen_snapshot: Optional[bool] = None) -> "ColormapSpec":
        name = str(raw.get("name") or "").strip()
        lut = _normalize_lut_array(raw.get("lut"))
        return cls(
            name=name,
            lut=tuple(tuple(float(v) for v in row) for row in lut),
            under=_normalize_rgba_tuple(raw.get("under")),
            over=_normalize_rgba_tuple(raw.get("over")),
            bad=_normalize_rgba_tuple(raw.get("bad")),
            display_name=str(raw.get("display_name") or name),
            provider_plugin_id=str(raw.get("provider_plugin_id") or ""),
            version=str(raw.get("version") or "1.0"),
            frozen_snapshot=bool(raw.get("frozen_snapshot", False)) if frozen_snapshot is None else bool(frozen_snapshot),
        )


def build_matplotlib_colormap(spec: ColormapSpec) -> ListedColormap:
    """根据 ``ColormapSpec`` 构造带特殊值规则（under/over/bad）的 Matplotlib 色带。"""
    arr = _normalize_lut_array(spec.lut)
    cmap = ListedColormap(arr, name=spec.name)
    extremes: Dict[str, Any] = {}
    if spec.under is not None:
        extremes["under"] = spec.under
    if spec.over is not None:
        extremes["over"] = spec.over
    if spec.bad is not None:
        extremes["bad"] = spec.bad
    if extremes:
        cmap.set_extremes(**extremes)
    return cmap


_CUSTOM_LOCK = threading.RLock()
_CUSTOM_COLORMAPS: Dict[str, ColormapSpec] = {}
_FROZEN_COLORMAPS: Dict[str, ColormapSpec] = {}


def register_custom_colormap(spec: ColormapSpec) -> ColormapSpec:
    """注册一个运行时具名色带（供选择器、画布渲染、局部增强和出版图共享）。"""
    with _CUSTOM_LOCK:
        _CUSTOM_COLORMAPS[spec.name] = spec
    return spec


def unregister_custom_colormap(name: str) -> bool:
    with _CUSTOM_LOCK:
        return _CUSTOM_COLORMAPS.pop(str(name or "").strip(), None) is not None


def register_frozen_colormap(spec: ColormapSpec) -> ColormapSpec:
    """登记配方携带的冻结色带快照（仅当活动提供者缺失时作为回退呈现）。"""
    frozen = ColormapSpec(
        name=spec.name,
        lut=spec.lut,
        under=spec.under,
        over=spec.over,
        bad=spec.bad,
        display_name=spec.display_name,
        provider_plugin_id=spec.provider_plugin_id,
        version=spec.version,
        frozen_snapshot=True,
    )
    with _CUSTOM_LOCK:
        _FROZEN_COLORMAPS[frozen.name] = frozen
    return frozen


def clear_custom_colormaps(*, include_frozen: bool = False) -> None:
    with _CUSTOM_LOCK:
        _CUSTOM_COLORMAPS.clear()
        if include_frozen:
            _FROZEN_COLORMAPS.clear()


def list_custom_colormaps() -> Tuple[ColormapSpec, ...]:
    with _CUSTOM_LOCK:
        return tuple(_CUSTOM_COLORMAPS.values())


def get_custom_colormap_spec(name: str, *, include_frozen: bool = True) -> Optional[ColormapSpec]:
    key = str(name or "").strip()
    with _CUSTOM_LOCK:
        spec = _CUSTOM_COLORMAPS.get(key)
        if spec is not None:
            return spec
        if include_frozen:
            return _FROZEN_COLORMAPS.get(key)
    return None


def list_colormap_options() -> List[str]:
    """返回完整可用色带名称列表（内置顺序不变，外部具名色带追加在后）。"""
    result = list(COLORMAP_OPTIONS)
    with _CUSTOM_LOCK:
        for name in _CUSTOM_COLORMAPS:
            if name not in result:
                result.append(name)
    return result


def get_colormap(
    name: Any,
    *,
    fallback_snapshot: Optional[Mapping[str, Any]] = None,
) -> Colormap:
    """统一解析内置、外部贡献或配方冻结快照色带。"""
    if isinstance(name, Colormap):
        return name
    key = str(name or DEFAULT_COLORMAP).strip() or DEFAULT_COLORMAP
    with _CUSTOM_LOCK:
        spec = _CUSTOM_COLORMAPS.get(key)
        frozen = _FROZEN_COLORMAPS.get(key)
    if spec is not None:
        return build_matplotlib_colormap(spec)
    try:
        return colormaps.get_cmap(key)
    except Exception:
        if isinstance(fallback_snapshot, Mapping):
            try:
                return build_matplotlib_colormap(ColormapSpec.from_dict(fallback_snapshot, frozen_snapshot=True))
            except Exception:
                pass
        if frozen is not None:
            return build_matplotlib_colormap(frozen)
        raise


def snapshot_colormap(name: str, *, samples: int = 256) -> Optional[Dict[str, Any]]:
    """把指定色带序列化为含采样值与 under/over/bad 规则的快照字典（便于配方保存）。"""
    key = str(name or "").strip()
    if not key:
        return None
    spec = get_custom_colormap_spec(key, include_frozen=True)
    if spec is not None:
        return spec.to_dict()
    try:
        cmap = get_colormap(key)
    except Exception:
        return None
    n = max(2, int(samples))
    lut = np.asarray(cmap(np.linspace(0.0, 1.0, n)), dtype=np.float64)
    return ColormapSpec(
        name=key,
        lut=tuple(tuple(float(v) for v in row) for row in lut),
        under=_normalize_rgba_tuple(cmap.get_under()),
        over=_normalize_rgba_tuple(cmap.get_over()),
        bad=_normalize_rgba_tuple(cmap.get_bad()),
        display_name=key,
    ).to_dict()


class LeveledColormap(Colormap):
    """Apply Gamma, then sample the selected interval of the base palette.

    A sampled Gamma palette quantizes the input before applying the curve.
    In particular, all inputs below 1/256 otherwise share the first color,
    even when Gamma should make their differences visible.  Only the final
    palette lookup is discrete here; the intensity coordinate stays precise.
    """

    def __init__(self, base_cmap, level_info, *, name=None):
        palette = get_colormap(base_cmap) if isinstance(base_cmap, str) else base_cmap
        if not isinstance(palette, Colormap):
            raise TypeError("base_cmap must be a Matplotlib colormap or its name.")
        power = float(level_info["gamma_power"])
        if not np.isfinite(power) or power <= 0:
            raise ValueError("Gamma power must be finite and positive.")
        super().__init__(name or f"{palette.name}_levels_{power:.4g}", N=palette.N)
        self.base_cmap = palette.copy()
        self.level_info = dict(level_info)
        self.gamma_power = power
        self.colormap_range = (
            float(level_info.get("colormap_start", 0.0)),
            float(level_info.get("colormap_end", 1.0)),
        )
        self._reverse = False
        self._rgba_bad = tuple(palette.get_bad())
        self._rgba_under = tuple(palette.get_under())
        self._rgba_over = tuple(palette.get_over())
        self.colorbar_extend = palette.colorbar_extend

    def _positions(self, values):
        clipped = np.clip(values, 0.0, 1.0)
        if self._reverse:
            clipped = 1.0 - clipped
        mapped = np.power(clipped, self.gamma_power)
        low, high = self.colormap_range
        return low + (high - low) * mapped

    def _init(self):
        # Matplotlib also uses the LUT for inspection and colorbar metadata.
        # Scalar-to-color evaluation below deliberately bypasses this LUT.
        self._lut = np.empty((self.N + 3, 4), dtype=np.float64)
        self._lut[:self.N] = self.base_cmap(self._positions(np.linspace(0.0, 1.0, self.N)))
        self._isinit = True
        self._set_extremes()

    def _set_extremes(self, bad=None, under=None, over=None):
        # Matplotlib 3.11 passes replacement colors here (``with_extremes``);
        # 3.10 calls this with no arguments and only re-applies the stored ones.
        if bad is not None:
            self._rgba_bad = tuple(to_rgba(bad))
        if under is not None:
            self._rgba_under = tuple(to_rgba(under))
        if over is not None:
            self._rgba_over = tuple(to_rgba(over))
        super()._set_extremes()
        self.base_cmap.set_extremes(
            bad=self._rgba_bad, under=self._rgba_under, over=self._rgba_over,
        )

    def _get_rgba_and_mask(self, X, alpha=None, bytes=False):
        if not self._isinit:
            self._init()
        source = np.ma.asarray(X)
        raw = np.asarray(np.ma.getdata(source))
        values = raw.astype(np.float64)
        if raw.dtype.kind in "biu":
            # Retain Colormap's integer-index convention. Floating inputs are
            # continuous coordinates and never pass through these indices.
            values = values / max(self.N - 1, 1)
            over = raw >= self.N
        else:
            over = values > 1.0
        bad = np.ma.getmaskarray(source) | np.isnan(values)
        positions = self._positions(values)
        positions = np.where(values < 0.0, -1.0, np.where(over, 2.0, positions))
        mapped = np.ma.array(positions, mask=bad, copy=False)
        rgba = self.base_cmap(mapped, alpha=alpha, bytes=bytes)
        return np.asarray(rgba), bad

    def __call__(self, X, alpha=None, bytes=False):
        rgba, _ = self._get_rgba_and_mask(X, alpha=alpha, bytes=bytes)
        return rgba if np.iterable(X) else tuple(rgba)

    def __copy__(self):
        result = super().__copy__()
        result.base_cmap = self.base_cmap.copy()
        result.level_info = dict(self.level_info)
        return result

    def resampled(self, lutsize):
        if not self._isinit:
            self._init()
        result = type(self)(self.base_cmap.resampled(lutsize), self.level_info, name=self.name)
        result._reverse = self._reverse
        return result

    def reversed(self, name=None):
        result = type(self)(self.base_cmap, self.level_info, name=name or f"{self.name}_r")
        result._reverse = not self._reverse
        result._rgba_bad = tuple(self.get_bad())
        result._rgba_under = tuple(self.get_over())
        result._rgba_over = tuple(self.get_under())
        return result


#: 新视图与缺少色带值的旧状态使用的默认色带。
DEFAULT_COLORMAP = "magma"

#: 主界面菜单与 Blender 导出窗口共用的色带顺序：magma、coolwarm 置顶，
#: 其余保持原有相对顺序（coolwarm 仅出现一次）。
COLORMAP_OPTIONS = [
    "magma", "coolwarm", "inferno", "plasma", "viridis", "cividis", "turbo",
    "afmhot", "hot", "gist_heat", "RdBu_r", "seismic", "Spectral", "jet",
    "rainbow", "nipy_spectral", "cubehelix", "twilight", "twilight_shifted",
    "Greys", "gray", "bone", "pink", "spring", "summer", "autumn", "winter",
    "cool", "hsv", "terrain", "ocean", "gnuplot", "gnuplot2",
]
