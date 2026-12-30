"""Bounded, Qt-free measurements in the page's logical X,Y,E grid."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy.ndimage import maximum_filter, rotate

from bandscope.core.crop_model import SPATIAL_KEYS, apply_crop_regions, index_interval
from bandscope.core.data_scope import ScopedDataVolume
from bandscope.core.rotation_geometry import xy_canvas_mask
from bandscope.processing.edc_operation import replay_axis_source_crops, spatial_source_from_context


class Rejected(Exception):
    """测量被拒绝：稳定错误码加可读细节（回执形状与 Agent 工具回执一致）。

    共享纯库不得依赖 `builtin.agent`，因此这里自带一份最小实现；纯库的测量入口
    只负责抛出，调用方按 `code` / `details` 决定如何呈现。
    """

    def __init__(self, code, **details):
        self.code = code
        self.details = details
        super().__init__(code)

    def receipt(self):
        return {"ok": False, "error_code": self.code, **self.details}


def invalid(field, expected, reason="invalid_value", action="按字段约束修正后只重试该步。"):
    return Rejected("invalid_arguments", field=field, expected=expected, reason=reason,
                    next_action=action, executed=False)


def snapshot_in_axis_order(snapshot):
    """返回依照快照坐标排列的数值和有效掩膜视图，扫描维保持在末尾。

    二维方阵无法从长度判断方向。必须使用提供者的布局声明，不能猜测转置。
    一维曲线的第二个 AxisSpec 描述强度，不占数组维。
    """
    data = np.asarray(snapshot.array)
    n = data.ndim
    if n not in (1, 2, 3, 4) or getattr(snapshot.kind, "value", snapshot.kind) != f"{n}d":
        raise ValueError("快照类型与数组维数不一致。")
    axes = tuple(snapshot.axes)
    if n == 1:
        axes = axes[:1]
    elif n == 4 and len(axes) == 3 and snapshot.scan is not None:
        axes += (snapshot.scan,)
    if len(axes) != n:
        raise ValueError("快照缺少与数组各维对应的坐标。")
    layout = (snapshot.metadata or {}).get("array_axis_order")
    if layout is None:
        if n == 2:
            raise ValueError("二维快照缺少 array_axis_order，无法确定行列对应的坐标。")
        layout = tuple(range(n))
    if (not isinstance(layout, (list, tuple)) or len(layout) != n
            or any(type(i) is not int for i in layout)
            or sorted(layout) != list(range(n)) or (n == 4 and layout[-1] != 3)):
        raise ValueError("快照维序声明无效。")
    order = tuple(layout.index(i) for i in range(n))
    values = data.transpose(order)
    for axis, length in zip(axes, values.shape):
        coords = np.asarray(axis.values)
        if coords.shape != (length,) or not np.isfinite(coords).all():
            raise ValueError("快照坐标长度或数值无效。")
    mask = snapshot.mask
    if mask is not None:
        mask = np.asarray(mask, dtype=bool)
        if mask.shape != data.shape:
            raise ValueError("快照有效掩膜与数值数组形状不一致。")
        mask = mask.transpose(order)
    return values, mask


@dataclass(frozen=True)
class Snapshot:
    raw: object
    coords: dict
    frames: tuple
    has_scan: bool
    angle: float = 0.
    crops: tuple = ()
    kind: str = "home"
    slice_params: dict = field(default_factory=dict)
    sources: dict = field(default_factory=dict)
    #: 调用方／页型提供者声明该快照是否为轴积分切片来源；None 时按 slice_params 推断。
    axis_slice: bool | None = None


def _is_axis_slice(source) -> bool:
    """调用方声明的页型差异：轴积分来源才走切片法向窗口与裁剪重放。"""
    declared = getattr(source, "axis_slice", None)
    if declared is not None:
        return bool(declared)
    return bool(source.slice_params)


@dataclass(frozen=True)
class Measurement:
    summary: dict
    values: np.ndarray | None = None
    counts: np.ndarray | None = None
    coordinates: np.ndarray | None = None


def _frame(source, low, high):
    raw = source.raw
    shape = raw.shape[:3]
    scoped = isinstance(raw, ScopedDataVolume)
    if scoped:
        data = raw.frame(low) if low == high else raw.time_integral(low, high)
    elif raw.ndim == 3:
        data = raw
    else:
        data = raw[..., low] if low == high else raw[..., low:high+1].sum(axis=3, dtype=np.float32)
    context = dict(view="3d", coords=source.coords, full_shape=shape, rotation_angle=source.angle)
    if abs(source.angle) >= 1e-6:
        if scoped:
            data = raw.materialize_3d(data)
        data = rotate(np.asarray(data, dtype=np.float32), source.angle, axes=(0, 1), reshape=False,
                      order=1, mode="constant", cval=0.)
        inside = xy_canvas_mask(shape[:2], source.angle)
        context["spatial_valid_mask"] = np.broadcast_to(inside[..., None], shape)
    elif scoped:
        context["data_bounds"] = raw.descriptor.spatial_bounds
    context["data"] = data
    if source.crops:
        context = apply_crop_regions(context, source.crops, rotation_angle=source.angle)
    if context.get("crop_empty") or context.get("view") != "3d":
        raise Rejected("empty_source")
    if not _is_axis_slice(source):
        return spatial_source_from_context(context, source.coords, raw)
    params = source.slice_params
    keys = [key for i, key in enumerate(SPATIAL_KEYS) if i != params["axis_index"]]
    return replay_axis_source_crops(
        page_kind=source.kind, params=params, source_context=context, coords=source.coords,
        raw_data=raw, plot_axes={"x_key": keys[0], "y_key": keys[1]},
        normal_index_bounds=(params["low"], params["up"]), rotation_angle=source.angle)


def _interval(source, key, limits, units):
    low, high = limits
    coords = source.coords[key]
    if low > high:
        raise invalid(key, "按数值从小到大提供两端")
    if units == "index":
        if type(low) is not int or type(high) is not int or low < 0 or high >= len(coords):
            raise invalid(key, f"整数索引 0–{len(coords)-1}")
        return low, high
    if source.sources.get(key) in ("index", "generated", "fallback"):
        raise invalid(key, "此轴未定标，请明确使用索引")
    if low < np.min(coords) or high > np.max(coords):
        raise invalid(key, "物理坐标必须落在数据域内")
    return index_interval(coords, low, high)


def _windows(source, args, bounds, roi_axes):
    units = args.get("units", "index")
    domain = {key: tuple(map(int, bounds[i*2:i*2+2])) for i, key in enumerate(SPATIAL_KEYS)}
    if _is_axis_slice(source):
        params = source.slice_params
        key = SPATIAL_KEYS[params["axis_index"]]
        a, b = domain[key]
        domain[key] = max(a, params["low"]), min(b, params["up"])
    ranges = {key: _interval(source, key, limits, units) for key, limits in args.get("ranges", {}).items()}
    if "boxes" in args and not ranges.keys().isdisjoint(roi_axes):
        raise invalid("boxes", "框选的两个轴不能再用 ranges 指定")
    if args["operation"] == "scan":
        supplied = set(ranges)
        if _is_axis_slice(source):
            supplied.add(SPATIAL_KEYS[source.slice_params["axis_index"]])
        if "boxes" in args:
            supplied.update(roi_axes)
        if supplied != set(SPATIAL_KEYS):
            raise invalid("ranges", "逐帧积分必须明确 X、Y、E 范围，切片法向沿用该页范围")
    windows = {**domain, **ranges}
    boxes = []
    for box in args.get("boxes", ()):
        boxes.append((*_interval(source, roi_axes[0], box[:2], units),
                      *_interval(source, roi_axes[1], box[2:], units)))
    if boxes:
        for axis, start in zip(roi_axes, (0, 2)):
            windows[axis] = min(box[start] for box in boxes), max(box[start+1] for box in boxes)
    else:
        boxes.append((*windows[roi_axes[0]], *windows[roi_axes[1]]))
    for key, (low, high) in windows.items():
        a, b = domain[key]
        if low < a or high > b or low > high:
            raise invalid(key, f"页面有效索引 {a}–{b}，请核对裁剪及切片范围")
    return windows, boxes, domain


def _stats(values, mask):
    count = int(mask.sum())
    total = float(np.sum(values, where=mask, dtype=np.float64)) if count else None
    return dict(valid=count, total=total, mean=total / count if count else None)


def _samples(frame, windows, boxes, roi_axes, domain, border=0):
    data, shape, bounds, mask = frame
    cuts = []
    for i, key in enumerate(SPATIAL_KEYS):
        start, stop = windows[key]
        extra = border if key in roi_axes else 0
        low, high = domain[key]
        cuts.append(slice(max(low, start-extra)-bounds[2*i], min(high, stop+extra)-bounds[2*i]+1))
    data = np.asarray(data)[tuple(cuts)]
    valid = np.isfinite(data)
    if mask is not None:
        mask = np.asarray(mask)
        if mask.shape == tuple(shape) and mask.shape != np.shape(frame[0]):
            mask = mask[tuple(slice(i, j+1) for i, j in zip(bounds[::2], bounds[1::2]))]
        valid &= mask[tuple(cuts)]
    # Keep a singleton dimension along the remaining axis, even for reversed plane order.
    def grid(key):
        i = SPATIAL_KEYS.index(key)
        lengths = [1, 1, 1]
        lengths[i] = data.shape[i]
        return np.arange(data.shape[i]).reshape(lengths) + cuts[i].start + bounds[2*i]

    x, y = map(grid, roi_axes)
    region = np.zeros(np.broadcast(x, y).shape, dtype=bool)
    outer = np.zeros_like(region)
    for a, b, c, d in boxes:
        region |= (a <= x) & (x <= b) & (c <= y) & (y <= d)
        if border:
            outer |= (a-border <= x) & (x <= b+border) & (c-border <= y) & (y <= d+border)
    if border:
        valid &= outer & ~region
    else:
        valid &= region
    return data, valid


def _sum(values, valid, axes):
    counts = valid.sum(axis=axes)
    totals = np.sum(values, axis=axes, where=valid, dtype=np.float64)
    totals[counts == 0] = np.nan
    return totals, counts


def _extrema(values, keys, source, windows, mode, limit=3):
    scores = values if mode == "max" else -values
    scores = np.where(np.isfinite(scores), scores, -np.inf)
    maxima = (scores == maximum_filter(scores, size=3)) & np.isfinite(scores)
    candidates = np.flatnonzero(maxima)
    order = np.argsort(-scores.ravel()[candidates], kind="stable")[:limit]
    points = []
    for flat in candidates[order]:
        index = np.unravel_index(flat, scores.shape)
        location = {key: windows[key][0] + int(offset) for key, offset in zip(keys, index)}
        points.append(dict(indices=location, value=float(values[index]),
                           coordinates={k: float(source.coords[k][i]) for k, i in location.items()}))
    return points


def _half_max(data, valid, normal, source, windows):
    """Report observed local maxima at both half-height edges. No band identification."""
    planes = np.moveaxis(data, normal, 0)
    masks = np.moveaxis(valid, normal, 0)
    masked = np.where(masks, planes, -np.inf)
    maxima = np.max(masked, axis=(1, 2))
    height = float(maxima.max())
    if height <= 0:
        return None
    hits = np.flatnonzero(maxima >= height / 2)
    start, end = map(int, (hits[0], hits[-1]))
    key = SPATIAL_KEYS[normal]
    offset = windows[key][0]
    others = [k for k in SPATIAL_KEYS if k != key]
    neighbors = []
    for i in sorted({j for edge in (start, end) for j in (edge-1, edge, edge+1) if 0 <= j < len(planes)}):
        if not np.isfinite(maxima[i]):
            continue
        matches = masks[i] & (planes[i] == maxima[i])
        first = np.unravel_index(matches.argmax(), matches.shape)
        point = {k: int(v) + windows[k][0] for k, v in zip(others, first)}
        point[key] = i + offset
        neighbors.append(dict(indices=point, maximum=float(maxima[i]), ties=int(matches.sum())))
    # Compare the peak positions of individual traces with sufficient amplitude.
    # This is different from the first sample crossing a threshold on a summed trace.
    peaks = []
    if planes[0].size <= 1_000_000:
        amplitudes = masked.max(axis=0)
        eligible = amplitudes >= height / 2
        locations = masked.argmax(axis=0)
        for i in sorted({int(locations[eligible].min()), int(locations[eligible].max())}):
            levels = np.where(eligible & (locations == i), amplitudes, -np.inf)
            at = np.unravel_index(levels.argmax(), levels.shape)
            point = {k: int(v) + windows[k][0] for k, v in zip(others, at)}
            point[key] = i + offset
            peaks.append(dict(indices=point, value=float(levels[at]), ties=int((levels == levels[at]).sum())))
    return dict(threshold=height / 2, trace_peak_extremes=peaks, indices=[start+offset, end+offset],
                coordinates=[float(source.coords[key][i+offset]) for i in (start, end)], neighbors=neighbors)


def _curve(summary, axis, coords, values, counts):
    if not np.isfinite(values).any():
        raise Rejected("empty_source")
    offset = 0 if axis == "delay" else summary["indices"][axis][0]
    peak = int(np.nanargmax(values))
    summary.update(axis=axis, points=len(values), peak_index=peak+offset,
                   peak_position=float(coords[peak]), peak_value=float(values[peak]),
                   missing=int(np.isnan(values).sum()))
    summary["checks"] = [
        dict(index=i+offset, coordinate=float(coords[i]), valid=int(counts[i]),
             total=float(values[i]) if counts[i] else None,
             mean=float(values[i]/counts[i]) if counts[i] else None)
        for i in sorted({0, len(values)//2, len(values)-1})]
    return Measurement(summary, values, counts, np.array(coords, copy=True))


def measure(source: Snapshot, args, check=lambda: None) -> Measurement:
    """Compute one bounded window → mask → reduction, never advance a page or scan."""
    check()
    op = args["operation"]
    axis = args.get("axis", "E")
    normal = SPATIAL_KEYS.index(axis)
    if np.prod(source.raw.shape[:3], dtype=np.int64) > 16_000_000:
        raise Rejected("measurement_limit")
    for key in SPATIAL_KEYS:
        coords = np.asarray(source.coords[key], dtype=float)
        if (coords.shape != (source.raw.shape[SPATIAL_KEYS.index(key)],) or not np.isfinite(coords).all()
                or not (np.all(np.diff(coords) > 0) or np.all(np.diff(coords) < 0))):
            raise Rejected("invalid_plot_axis")
    if op == "scan":
        if not source.has_scan or source.raw.ndim != 4 or source.raw.shape[3] < 2:
            raise Rejected("no_scan", next_action="无扫描维，请确认改求单帧总量或能量剖面。")
        if source.raw.shape[3] > 4096 or np.prod(source.raw.shape) > 512_000_000:
            raise Rejected("measurement_limit")
    frame = _frame(source, *(source.frames if op != "scan" else (0, 0)))
    roi_axes = tuple(args.get("roi_axes", ("X", "Y")))
    if len(roi_axes) != 2 or len(set(roi_axes)) != 2 or not set(roi_axes).issubset(SPATIAL_KEYS):
        raise invalid("roi_axes", "按顺序提供 X、Y、E 中两个不同的轴")
    windows, boxes, domain = _windows(source, args, frame[2], roi_axes)
    summary = dict(operation=op, indices=windows, boxes=boxes, roi_axes=roi_axes,
                   coordinates={k: [float(source.coords[k][i]) for i in limits] for k, limits in windows.items()},
                   rotation=source.angle, frames=source.frames, background=None)
    if op == "scan":
        coords = source.coords["delay"]
        if len(coords) != source.raw.shape[3] or not np.isfinite(coords).all():
            raise Rejected("invalid_plot_axis")
        values, counts = [], []
        for i in range(len(coords)):
            check()
            current = frame if i == 0 else _frame(source, i, i)
            if current[2] != frame[2]:
                raise Rejected("stale_target", reason="scan_changed", field="revision",
                               executed=False, requires_user=False,
                               next_action="扫描帧在计算期间发生变化：请调用 describe_page 重新读取同一页面"
                                           "与帧范围，核对后再只重试该步骤，不要沿用旧 revision。")
            stats = _stats(*_samples(current, windows, boxes, roi_axes, domain))
            counts.append(stats["valid"])
            values.append(stats["total"] if stats["valid"] else np.nan)
        summary.update(frames=(0, len(coords)-1))
        return _curve(summary, "delay", coords, np.array(values), np.array(counts))
    data, valid = _samples(frame, windows, boxes, roi_axes, domain)
    if not valid.any():
        raise Rejected("empty_source")
    summary.update(_stats(data, valid))
    if "border" in args:
        other, = (k for k in SPATIAL_KEYS if k not in roi_axes)
        definition = f"{''.join(roi_axes)} outer ring, same {other} window"
        summary["background"] = dict(width=args["border"], definition=definition,
                                     **_stats(*_samples(frame, windows, boxes, roi_axes, domain, args["border"])))
    if op == "stats":
        return Measurement(summary)
    if op == "profile":
        summary["half_max"] = _half_max(data, valid, normal, source, windows)
        values, counts = _sum(data, valid, tuple(i for i in range(3) if i != normal))
        a, b = windows[axis]
        return _curve(summary, axis, source.coords[axis][a:b+1], values, counts)
    keys = tuple(k for k in SPATIAL_KEYS if k != axis)
    if np.prod([data.shape[i] for i in range(3) if i != normal]) > 1_000_000:
        raise Rejected("measurement_limit")
    summary.update(axis=axis, axes=keys)
    if op == "map":
        values, counts = _sum(data, valid, normal)
        summary["whole_plane"] = (not _is_axis_slice(source) and axis in args.get("ranges", {})
                                  and len(boxes) == 1 and all(windows[k] == domain[k] for k in keys))
        summary["whole_xy"] = axis == "E" and summary["whole_plane"]
        return Measurement(summary, values, counts)
    summary["candidates"] = []
    preview = None
    for layer in args.get("layers", [None]):
        check()
        if layer is None:
            values, _ = _sum(data, valid, normal)
        else:
            low, high = windows[axis]
            if not low <= layer <= high:
                raise invalid("layers", f"{axis} 层需在 {low}–{high} 内")
            values = np.where(valid.take(layer-low, axis=normal), data.take(layer-low, axis=normal), np.nan)
        peaks = _extrema(values, keys, source, windows, args.get("extrema", "max"))
        summary["candidates"].append(dict(layer=layer, points=peaks))
        if preview is None and peaks:
            preview = values
            summary["preview_layer"] = layer
    return Measurement(summary, preview)
