"""Resolve independent color and opacity channels without modifying science data."""
import copy
import threading
import weakref

import numpy as np

from bandscope.core.display_style import is_independent, normalization_policy
from bandscope.core.local_enhancement import DEFAULT_STYLE, matching_regions, region_slices
from bandscope.processing.display_transfer import (
    channels,
    display_unit_distance,
    level_info,
    normalization_range,
    opacity_reference_distance,
    rebase_opacity,
    volume_unit_distance,
)
from bandscope.processing.gpu_display import array_key

_RANGE_CACHE = {}
_HISTOGRAM_CACHE = {}
_OUTSIDE_CACHE = {}
_RANGE_CACHE_LOCK = threading.RLock()
_RANGE_CACHE_LIMIT = 24
# 区域外样本是完整结果的一份副本（3D 体数据可达数十 MB），只留最近几份。
_OUTSIDE_CACHE_LIMIT = 4


def _range_key(data, style, include_zero):
    values = np.asarray(data)
    key, base = array_key(values)
    return (key, normalization_policy(style), bool(include_zero)), base


def cached_finite_range(data, style=None, *, include_zero=False):
    """Return ``(cache_hit, range)`` without starting a synchronous statistic."""
    values = np.asarray(data)
    key, base = _range_key(values, style, include_zero)
    with _RANGE_CACHE_LOCK:
        entry = _RANGE_CACHE.get(key)
        if entry is not None and entry[0]() is not None:
            return True, entry[1]
    return False, None


def cumulative_counts(values, thresholds):
    finite = np.sort(np.asarray(values)[np.isfinite(values)].ravel())
    thresholds = np.asarray(thresholds, dtype=np.float64).ravel()
    return finite.size - np.searchsorted(finite, thresholds, side="left")


def cached_cumulative_histogram(data, *, bin_count=256):
    values = np.asarray(data)
    key, base = array_key(values)
    cache_key = (key, int(bin_count))
    with _RANGE_CACHE_LOCK:
        entry = _HISTOGRAM_CACHE.get(cache_key)
        if entry is not None and entry[0]() is not None:
            return True, entry[1]
    return False, None


def cumulative_histogram(data, *, bin_count=256, allow_compute=True):
    hit, result = cached_cumulative_histogram(data, bin_count=bin_count)
    if hit or not allow_compute:
        return result
    values = np.asarray(data)
    finite = np.sort(values[np.isfinite(values)].ravel())
    if finite.size == 0:
        thresholds = np.asarray([], dtype=np.float64)
        counts = np.asarray([], dtype=np.int64)
        data_range = None
    else:
        low, high = float(finite[0]), float(finite[-1])
        data_range = (low, high)
        thresholds = (np.asarray([low], dtype=np.float64) if high <= low else
                      np.linspace(low, high, max(2, int(bin_count)), dtype=np.float64))
        counts = finite.size - np.searchsorted(finite, thresholds, side="left")
    thresholds.setflags(write=False)
    counts.setflags(write=False)
    result = {"thresholds": thresholds, "counts": counts,
              "data_range": data_range, "total": int(finite.size)}
    key, base = array_key(values)
    cache_key = (key, int(bin_count))
    with _RANGE_CACHE_LOCK:
        _HISTOGRAM_CACHE[cache_key] = (weakref.ref(base), result)
        if len(_HISTOGRAM_CACHE) > _RANGE_CACHE_LIMIT:
            for stale_key, item in list(_HISTOGRAM_CACHE.items()):
                if item[0]() is None:
                    _HISTOGRAM_CACHE.pop(stale_key, None)
            while len(_HISTOGRAM_CACHE) > _RANGE_CACHE_LIMIT:
                _HISTOGRAM_CACHE.pop(next(iter(_HISTOGRAM_CACHE)))
    return result


def finite_range(data, style=None, *, include_zero=False, allow_compute=True):
    values = np.asarray(data)
    hit, result = cached_finite_range(values, style, include_zero=include_zero)
    if hit or not allow_compute:
        return result
    key, base = _range_key(values, style, include_zero)
    result = _measure_range(values, style, include_zero)
    with _RANGE_CACHE_LOCK:
        _RANGE_CACHE[key] = (weakref.ref(base), result)
        if len(_RANGE_CACHE) > _RANGE_CACHE_LIMIT:
            for stale_key, item in list(_RANGE_CACHE.items()):
                if item[0]() is None:
                    _RANGE_CACHE.pop(stale_key, None)
            while len(_RANGE_CACHE) > _RANGE_CACHE_LIMIT:
                _RANGE_CACHE.pop(next(iter(_RANGE_CACHE)))
    return result


def _measure_range(values, style=None, include_zero=False):
    policy = normalization_policy(style)
    if policy[0] == "legacy" and not np.any(np.isfinite(values)):
        return None
    if policy[0] in {"legacy", "full"}:
        from bandscope.processing import gpu_display

        handled, result = gpu_display.try_finite_range(values)
        if handled:
            if result is not None and include_zero:
                result = (min(0.0, result[0]), max(0.0, result[1]))
            return result
    return normalization_range(values, style, include_zero=include_zero)


def clear_range_cache():
    with _RANGE_CACHE_LOCK:
        _RANGE_CACHE.clear()
        _HISTOGRAM_CACHE.clear()
        _OUTSIDE_CACHE.clear()


def owned_slices(context, state):
    """已启用且落在当前样本域内的区域切片；背景统计与直方图据此剔除样本。"""
    result = []
    for region in matching_regions(context, state.get("regions", [])):
        if not region.get("enabled", True):
            continue
        slices = region_slices(context, region)
        if slices is not None:
            result.append(slices)
    return result


def outside_samples(source, owned):
    """区域外样本的一份稳定副本；没有区域拥有样本时返回来源本身。

    范围与直方图缓存按“拥有缓冲 + 偏移”命中，而区域外的样本每次都要重新拼出来。
    这里按来源缓冲与区域几何缓存副本，来源缓冲被回收时条目随之失效；区域覆盖了
    全部样本时没有背景可统计，沿用完整结果。
    """
    values = np.asarray(source)
    if not owned:
        return values
    key, base = array_key(values)
    cache_key = (key, tuple(owned))
    with _RANGE_CACHE_LOCK:
        entry = _OUTSIDE_CACHE.get(cache_key)
        if entry is not None and entry[0]() is not None:
            return entry[1]
    mask = np.zeros(values.shape, dtype=bool)
    for slices in owned:
        mask[slices] = True
    outside = values[~mask]
    if outside.size == 0:
        return values
    with _RANGE_CACHE_LOCK:
        _OUTSIDE_CACHE[cache_key] = (weakref.ref(base), outside)
        if len(_OUTSIDE_CACHE) > _OUTSIDE_CACHE_LIMIT:
            for stale in [k for k, item in _OUTSIDE_CACHE.items() if item[0]() is None]:
                _OUTSIDE_CACHE.pop(stale, None)
            while len(_OUTSIDE_CACHE) > _OUTSIDE_CACHE_LIMIT:
                _OUTSIDE_CACHE.pop(next(iter(_OUTSIDE_CACHE)))
    return outside


def _rebased_alpha(alpha, source_distance, target_distance):
    if source_distance <= 0.0 or target_distance <= 0.0 or np.isclose(source_distance, target_distance):
        return alpha
    return rebase_opacity(alpha, source_distance, target_distance).astype(np.float32)


def resolve_display(context, state, *, background_locked_range=None, region_data=None,
                    previous=None, update=("color", "alpha")):
    """Statistics use original samples outside every enabled region; later regions own overlaps."""
    regions = matching_regions(context, state.get("regions", []))
    background_style = state.get("background", DEFAULT_STYLE)
    update = frozenset(update)
    if regions or previous is None or not is_independent(background_style):
        previous = None
        update = frozenset(("color", "alpha"))
    background_colormap_range = tuple(background_style.get("colormap_range", (0.0, 1.0)))
    if (not regions and not is_independent(background_style)
            and background_colormap_range == (0.0, 1.0)):
        return None
    source = np.asarray(context["data"])
    view = context["view"]
    include_zero = view == "3d" and bool(context.get("enhancement_include_zero", context.get("include_zero")))
    background_include_zero = view == "3d" and bool(context.get("include_zero"))
    region_data = region_data or {}
    full_shape = context.get("full_shape", source.shape)
    spacing = context.get("spacing")
    if spacing is None:
        from bandscope.core.drawing_ratio import legacy_full_spacing

        spacing = legacy_full_spacing(full_shape)
    legacy_distance = volume_unit_distance(source.shape, spacing) if view == "3d" else 0.0
    unified_distance = opacity_reference_distance(full_shape, spacing) if view == "3d" else 0.0
    candidates = []
    for region in regions:
        slices = region_slices(context, region)
        values = region_data.get(region["region_id"], source[slices] if slices is not None else None)
        if slices is not None and values is not None and np.shape(values) != source[slices].shape:
            raise ValueError("增强区域的数据形状与裁剪范围不匹配。")
        style = state.get("common_style", DEFAULT_STYLE) if state.get("common") else region.get("style", DEFAULT_STYLE)
        actual = finite_range(values) if slices is not None and values is not None else None
        measured = finite_range(values, style) if slices is not None and values is not None else None
        if measured is not None and include_zero and not is_independent(style):
            measured = (min(0.0, measured[0]), max(0.0, measured[1]))
        candidates.append((region, slices, actual, measured, values, style))
    shared_range = None
    if state.get("common"):
        ranges = [measured for region, _, actual, measured, _, _ in candidates
                  if region.get("enabled", True) and measured is not None]
        if ranges:
            shared_range = (min(r[0] for r in ranges), max(r[1] for r in ranges))
        shared_range = state.get("common_locked_range") or shared_range
    owners = np.zeros(source.shape, dtype=np.int32)
    resolved = []
    any_independent = is_independent(background_style)
    for region, slices, actual, measured, values, style in candidates:
        any_independent = any_independent or is_independent(style)
        data_range = shared_range if state.get("common") else region.get("locked_range") or measured
        status = ("disabled" if not region.get("enabled", True) else "empty" if actual is None
                  else "constant" if data_range is None or data_range[1] <= data_range[0] else "ready")
        record = dict(
            region,
            data_range=data_range,
            status=status,
            level_info=level_info(
                data_range, style["levels"],
                colormap_range=style.get("colormap_range", (0.0, 1.0)),
            ),
            style=dict(style),
            slices=slices,
            normalization_range=data_range,
        )
        if context.get("enhancement_errors", {}).get(region["region_id"]):
            record["error"] = context["enhancement_errors"][region["region_id"]]
        if view == "3d" and values is not None:
            record["opacity_unit_distance"] = volume_unit_distance(np.shape(values), spacing)
        resolved.append(record)
        if status in {"ready", "constant"}:
            owners[slices] = len(resolved)
    target_distance = unified_distance if any_independent else legacy_distance
    # 背景归一化只看区域外的样本：区域内的极值不参与背景的 min/max。
    owned = [region["slices"] for region in resolved
             if region["status"] in {"ready", "constant"}]
    bg_range = background_locked_range or finite_range(
        outside_samples(source, owned), background_style,
        include_zero=background_include_zero and not is_independent(background_style),
    )
    bg_info = level_info(
        bg_range, background_style["levels"],
        colormap_range=background_colormap_range,
    )
    color, alpha = channels(
        source, bg_info, background_style["opacity_mode"], view=view,
        style=background_style, unit_distance=target_distance,
        color=previous["color"] if previous is not None and "color" not in update else None,
        alpha=previous["alpha"] if previous is not None and "alpha" not in update else None,
    )
    if view == "3d" and any_independent and not is_independent(background_style):
        alpha = _rebased_alpha(alpha, legacy_distance, target_distance)
    for index, region in enumerate(resolved, 1):
        if region["status"] not in {"ready", "constant"}:
            continue
        slices = region["slices"]
        values = candidates[index - 1][4]
        style = region["style"]
        c, a = channels(
            values, region["level_info"], style["opacity_mode"], view=view,
            style=style, unit_distance=target_distance,
        )
        if view == "3d" and not is_independent(style):
            source_distance = region.get("opacity_unit_distance", legacy_distance)
            a = _rebased_alpha(a, source_distance, target_distance)
        mask = owners[slices] == index
        color[slices][mask] = c[mask]
        alpha[slices][mask] = a[mask]
    return {
        "color": color,
        "alpha": alpha,
        "background_level_info": bg_info,
        "background_style": copy.deepcopy(background_style),
        "background_range": (bg_info["data_min"], bg_info["data_max"]),
        "regions": resolved,
        "common": bool(state.get("common")),
        "active": any(r["status"] in {"ready", "constant"} for r in resolved),
        "independent": any_independent,
        "opacity_unit_distance": target_distance,
        "revision": int(state.get("revision", 0)),
        "owners": owners,
        "color_rules": [],
        "region_data": {r["region_id"]: values for r, _, _, _, values, _ in candidates if values is not None},
        "geometry_context": {k: v for k, v in context.items() if k != "data"},
    }


def orient_2d(values, slice_info):
    image = np.asarray(values).T
    if slice_info.get("display_e_flip") and int(slice_info["axis"]) in (0, 1):
        image = image[::-1]
    return image
