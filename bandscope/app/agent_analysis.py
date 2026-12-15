"""Read-only page binding, session-local measurements and explicit publication."""
from __future__ import annotations

import copy
import secrets
import threading
import time
import weakref
from concurrent.futures import Future
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
from PyQt5.QtCore import QEventLoop, QTimer

from bandscope.agent import policy
from bandscope.agent.tools import Rejected, invalid
from bandscope.app.analysis_operations import (
    EdcAnalysisRequest, register_analysis_page, resolve_target, runtime_for,
)
from bandscope.app.result_export_operations import display_flip_for_target
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.crop_model import SPATIAL_KEYS
from bandscope.core.data_scope import ScopedDataVolume
from bandscope.processing.scientific_analysis import Snapshot, Measurement, measure
from bandscope.rendering.agent_plot import render_plot

LIFETIME = 3600
MAX_RESULTS = 64
MAX_BYTES = 256 * 1024**2
MEASURE_TIMEOUT = 180.0


def _cancel_requested(cancelled) -> bool:
    """Accept None, callable, CancelToken (.cancelled) or threading.Event."""
    if cancelled is None:
        return False
    try:
        flag = getattr(cancelled, "cancelled", None)
        if flag is not None:
            return bool(flag() if callable(flag) else flag)
        is_set = getattr(cancelled, "is_set", None)
        if callable(is_set):
            return bool(is_set())
        if callable(cancelled):
            return bool(cancelled())
    except Exception:
        return True
    return False


def _report_progress(progress, fraction, message) -> None:
    if progress is None:
        return
    try:
        progress(float(fraction), str(message))
    except Exception:
        pass


def snapshot(runtime, spec):
    """Capture immutable page parameters and pin the display volume without copying a 4D source."""
    raw, coords = runtime._get_display_state_for_spec(spec)
    if raw is None or not coords:
        raise Rejected("source_unavailable")
    params = spec.params
    home = params
    axis = {}
    if spec.page_kind == "home":
        if params.get("home_slice_info", runtime.home_slice_info) is not None:
            raise Rejected("unsupported_page_kind")
    else:
        frozen = params.get("source_3d") or {}
        if frozen.get("page_kind", "home") != "home" or frozen.get("data_scope_id", spec.data_scope_id) != spec.data_scope_id:
            raise Rejected("unsupported_page_kind")
        home = frozen.get("params", {})
        axis = copy.deepcopy({k: params[k] for k in (
            "axis_index", "low", "up", "crop_regions", "crop_base_rect", "crop_rect") if k in params})
    scoped = isinstance(raw, ScopedDataVolume)
    view = (raw.values if scoped else np.asarray(raw)).view()
    view.flags.writeable = False
    if scoped:
        view = ScopedDataVolume(raw.descriptor, view)
    core = runtime.core
    assignment = getattr(core, "axis_assignment", None)
    has_scan = assignment.has_scan if assignment is not None else core.has_time_axis
    return Snapshot(view, {k: np.array(coords[k], copy=True) for k in (*SPATIAL_KEYS, "delay") if k in coords},
                    tuple(map(int, runtime._time_indices_for_spec(spec))), bool(has_scan),
                    float(runtime._rotation_angle_for_spec(spec)), tuple(copy.deepcopy(home.get("crop_regions") or ())),
                    spec.page_kind, axis, dict(core.coord_sources))


def compute_measure(source, options, *, cancel_token=None, progress=None,
                    timeout=MEASURE_TIMEOUT, clock=time.monotonic):
    """后台线程：只接收已核对的 Snapshot 与选项，不触碰 Qt 或窗口控件。

    取消（cancel_token.cancelled / callable / Event）与超时都抛出
    Rejected("measurement_limit")；progress(fraction, message) 仅作提示。
    """
    deadline = clock() + max(0.001, float(timeout))

    def guard():
        if _cancel_requested(cancel_token) or clock() > deadline:
            raise Rejected("measurement_limit")

    _report_progress(progress, 0.0, "开始只读测量")
    guard()
    result = measure(source, options, guard)
    _report_progress(progress, 1.0, "只读测量计算完成")
    return result


def _compute(source, args, check):
    """Worker sees only arrays and plain metadata. Keep stop/revoke responsive on both entry paths."""
    future = Future()
    cancel = threading.Event()
    deadline = time.monotonic() + MEASURE_TIMEOUT

    def guard():
        if cancel.is_set() or time.monotonic() > deadline:
            raise Rejected("measurement_limit")

    def run():
        try:
            future.set_result(compute_measure(source, args, cancel_token=cancel,
                                              timeout=MEASURE_TIMEOUT))
        except Exception as exc:
            future.set_exception(exc)

    threading.Thread(target=run, name="BandScope measurement", daemon=True).start()
    loop = QEventLoop()
    timer = QTimer()
    timer.timeout.connect(loop.quit)
    timer.start(20)
    try:
        while not future.done():
            check()
            guard()
            loop.exec_()
        check()
        return future.result()
    finally:
        cancel.set()
        timer.stop()


@dataclass
class Temporary:
    revision: str
    result: Measurement
    options: dict
    expires: float
    previewed: bool = False
    committed: str | None = None

    @property
    def size(self):
        return sum(a.nbytes for a in (self.result.values, self.result.counts, self.result.coordinates)
                   if a is not None)


def _options(session, source, page, args):
    options = {k: copy.deepcopy(v) for k, v in args.items() if k not in {
        "source_id", "page_id", "revision", "image_id", "panel", "region"}}
    if "image_id" in args:
        panel, _, origin = session.panel(page, args)
        if origin is not None and len(session.results[origin].result.summary["boxes"]) > 1:
            raise invalid("image_id", "多框预览可能含空隙，请显式指定原始网格上的 boxes 与范围。")
        ranges = dict(options.get("ranges", {}))
        if set(ranges).intersection(panel.axes):
            raise invalid("ranges", "图上选区已给出面内范围，只能另给法向窗")
        options.setdefault("roi_axes", list(panel.axes))
        ranges.update(zip(panel.axes, panel.locate(source.coords, args["region"])))
        if options["operation"] != "profile" and "layers" not in options:
            ranges.setdefault(SPATIAL_KEYS[panel.normal], panel.layers)
        options["ranges"] = ranges
    return options


def preview_context(temporary, runtime, spec):
    result = temporary.result
    meta = result.summary
    if result.coordinates is not None:
        return dict(view="1d", x_axis_key=meta["axis"], x_data=result.coordinates, y_data=result.values)
    if result.values is None:
        return None
    normal = SPATIAL_KEYS.index(meta["axis"])
    x, y = (meta["indices"][k] for k in meta["axes"])
    layer = meta.get("preview_layer")
    limits = meta["indices"][meta["axis"]] if layer is None else (layer, layer)
    marks = next((group["points"] for group in meta.get("candidates", ()) if group["layer"] == layer), [])
    return dict(view="2d", data=result.values, coords=runtime._get_display_state_for_spec(spec)[1],
                slice_info=dict(axis=normal, range=limits), candidate_marks=marks,
                plot_logical_bounds=dict(x_low=x[0], x_up=x[1], y_low=y[0], y_up=y[1]))


def _geometry_compatible(session, old_rev, new_rev):
    if old_rev == new_rev:
        return True
    memory = getattr(session, "memory", None)
    versions = getattr(memory, "versions", None) if memory is not None else None
    if not isinstance(versions, dict):
        return False
    before = versions.get(old_rev)
    after = versions.get(new_rev)
    if not (isinstance(before, dict) and isinstance(after, dict)):
        return False
    if before.get("target") != after.get("target"):
        return False
    return all(before.get(k) == after.get(k) for k in ("instance", "scan", "axes", "page"))


def require_temporary(session, page, rid):
    item = session.results.get(rid)
    if not item or not _geometry_compatible(session, item.revision, page["revision"]) or item.expires <= time.monotonic():
        raise Rejected("result_expired", executed=False, next_action="临时结果无法核对，请按原范围重新试算。")
    return item


def _publish(session, target, page, args, temporary):
    if temporary.committed:
        raise Rejected("repeated_operation", executed=False, next_action="结果已登记，请回读原页。")
    result = temporary.result
    meta = result.summary
    scan = meta["operation"] == "scan"
    if scan:
        artifact = "slice_dos"
    elif meta.get("whole_plane"):
        normal = SPATIAL_KEYS.index(meta["axis"])
        plane = ("YZ", "XZ", "XY")[normal]
        artifact = "slice_" + plane.lower()
    else:
        raise invalid("artifact", "只可提交 scan 或三维主页明确给出法向窗的整幅 map")
    if args["artifact"] != artifact:
        raise invalid("artifact", f"当前试算的对应产物为 {artifact}，请核对预览方向")
    needs_confirm = policy.decide(getattr(session, "policy", policy.DEFAULT_LEVEL), policy.COMMIT) == "ask"
    if needs_confirm:
        detail = dict(artifact=args["artifact"], source_id=page["source_id"], page_id=page["page_id"],
                      criterion=args["criterion"], measured=meta, axes=page["axes"])
        if not session.confirm or not session.confirm("commit_result", detail):
            raise Rejected("declined")
        session.recheck(page)
    if temporary.expires <= time.monotonic():
        raise Rejected("result_expired")
    w = session.window
    request = EdcAnalysisRequest(page["source_id"], page["page_id"])
    target = resolve_target(w, request)
    runtime = runtime_for(w, target)
    spec = target.spec
    identity = getattr(runtime.core, "source_identity", None)
    if identity is not None and not identity.future.done():
        raise Rejected("render_pending", executed=False)
    provenance = dict(version=1, operator="measure", source_revision=page["revision"],
                      source_digest=identity.future.result() if identity is not None else None,
                      scope=spec.data_scope_id, crop_regions=copy.deepcopy(spec.params.get("crop_regions", [])),
                      denoise=copy.deepcopy(runtime.global_denoise_methods),
                      denoise_generation=w._session_denoise_generation(target.session),
                      source_kind=page["kind"], options=temporary.options, measurement=meta,
                      criterion=args["criterion"], axes=page["axes"], mask="page crops and finite samples")
    params = dict(measurement=provenance)
    if scan:
        title, kind = "切片内强度积分", "slice_dos"
        params["measured_scan"] = dict(x=result.coordinates.copy(), y=result.values.copy(),
                                       valid=result.counts.copy())
    else:
        title, kind = plane + " 切片", "axis_integral"
        key = meta["axis"]
        a, b = meta["indices"][key]
        coords = runtime.core.coords[key]
        interval = AxisInterval.from_indices(coords, a, b, axis_key=key, locked=a == b)
        params.update(axis_index=normal, axis_name="XYZ"[normal]+"轴", low=a, up=b, mid=(a+b)//2,
                      axis_interval=interval.as_dict(), source_page_kind="home",
                      source_3d=runtime._freeze_axis_source_page(spec),
                      source_rotation_angle=meta["rotation"],
                      **runtime._time_interval_params_for_spec(spec))
        params["3d_source_page_id"] = spec.page_id
    frozen = SimpleNamespace(title=title, page_kind=kind, page_params=params,
                             source_page_id=spec.page_id, source_title=spec.title,
                             data_scope_id=spec.data_scope_id)
    pid, _ = register_analysis_page(w, request, target, frozen)
    temporary.committed = pid
    # Verify the registered object, including its actual axes and data, before reporting success.
    created = resolve_target(w, EdcAnalysisRequest(target.source_id, pid))
    context = runtime_for(w, created)._compute_render_context(created.spec)
    valid = (created.spec.page_kind == kind and created.spec.source_page_id == spec.page_id)
    if scan:
        valid = (valid and context["x_axis_key"] == "delay"
                 and np.array_equal(context["x_data"], result.coordinates)
                 and np.array_equal(context["y_data"], result.values, equal_nan=True))
    else:
        valid = (valid and context["slice_info"]["axis"] == normal
                 and tuple(context["slice_info"]["range"]) == (a, b))
    if not valid:
        raise RuntimeError("publication mismatch")
    return dict(ok=True, source_id=target.source_id, page_id=pid, result_page_id=pid,
                kind=kind, source_page_id=spec.page_id, measurement=meta, verified=True,
                summary=title + "已登记并回读")


def prepare_measure(session, target, page, args, *, runtime=None):
    """界面线程：短暂取数并核对参数，产出可交给后台的 Snapshot 与纯选项。"""
    now = time.monotonic()
    results = session.results
    for rid in list(results):
        if results[rid].expires <= now:
            del results[rid]
    if runtime is None:
        runtime = runtime_for(session.window, target)
    source = snapshot(runtime, target.spec)
    options = _options(session, source, page, args)
    return source, options


def _register_temporary(session, page, options, value):
    """界面线程：核对大小上限、淘汰旧临时结果、登记并安排过期释放。"""
    results = session.results
    item = Temporary(page["revision"], value, options, time.monotonic() + LIFETIME)
    if item.size > MAX_BYTES:
        raise Rejected("measurement_limit")
    while len(results) >= MAX_RESULTS or sum(r.size for r in results.values()) + item.size > MAX_BYTES:
        del results[next(iter(results))]
    rid = secrets.token_hex(12)
    results[rid] = item
    owner = weakref.ref(session)

    def release():
        grant = owner()
        if grant is not None:
            grant.results.pop(rid, None)

    QTimer.singleShot(LIFETIME * 1000, release)
    return rid


def finish_measure(session, target, page, options, value):
    """界面线程：复核页面版本、登记临时结果并返回与同步入口一致的回执。"""
    session.recheck(page)
    rid = _register_temporary(session, page, options, value)
    return dict(ok=True, source_id=target.source_id, page_id=target.spec.page_id,
                revision=page["revision"], result_id=rid,
                measured=copy.deepcopy(value.summary), axes=page["axes"],
                summary="只读试算完成 · " + options["operation"])


def analysis_call(session, target, name, page, args):
    now = time.monotonic()
    results = session.results
    for rid in list(results):
        if results[rid].expires <= now:
            del results[rid]
    runtime = runtime_for(session.window, target)
    base = dict(ok=True, source_id=target.source_id, page_id=target.spec.page_id, revision=page["revision"])
    if name == "measure":
        source, options = prepare_measure(session, target, page, args, runtime=runtime)
        value = _compute(source, options, session._check)
        return finish_measure(session, target, page, options, value)
    rid = args["result_id"]
    item = require_temporary(session, page, rid)
    if name == "commit_result":
        return _publish(session, target, page, args, item)
    result = dict(base, result_id=rid, measured=copy.deepcopy(item.result.summary), axes=page["axes"],
                  summary="已预览 · 请核对实测范围与判据")
    context = preview_context(item, runtime, target.spec)
    if context is not None and (args.get("image") or session.show_preview):
        png, panels, metadata = render_plot(context, page, {}, flip=display_flip_for_target(session.window, target))
        if session.show_preview:
            # The approval card already shows the exact PNG when sending needs confirmation.
            in_card = args.get("image") and session.needs_image_confirmation
            session.show_preview(None if in_card else png, result)
        if args.get("image"):
            result.update(session.approve_plot(page, png, panels, metadata, origin=rid, tool=name))
    elif args.get("image"):
        raise invalid("image", "此统计结果只有摘要，请用 map 或 profile 预览数据图")
    elif session.show_preview:
        session.show_preview(None, result)
    session.recheck(page)
    item.previewed = True
    return result
