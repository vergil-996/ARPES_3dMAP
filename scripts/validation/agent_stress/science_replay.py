"""Deterministic host replays. Never count these calls as independent model decisions."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time

import numpy as np

from .science_live import hexagon, setup


def digest(array):
    return hashlib.sha256(np.ascontiguousarray(array).view(np.uint8)).hexdigest()


def measure(host, session, page, **conditions):
    result = host.execute_tool("measure", dict(page_id=page, **conditions), session_id=session.id, record_call=False)
    assert result["ok"], result
    return result


def revoke_at_delivery(host, session, row, other, repeat, reverse):
    """Finish on a real worker, mutate permissions only on the UI thread."""
    from bandscope.builtin.agent import operations
    from bandscope.builtin.agent.tools import Rejected
    args = dict(page_id=row["page"], operation="scan_peaks", regions=[{"id": "all", "ranges": {}}])
    times = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        for i in range(repeat):
            prepared = operations.prepare_deferred_measurement(host, session, args)
            future = pool.submit(operations.compute_deferred_measurement, prepared)
            if reverse:
                host.toggle_source(session.id, row["source"], False)
                host.toggle_source(session.id, row["source"], True)
            result = future.result(timeout=10)
            finished = time.monotonic()
            if not reverse:
                host.toggle_source(session.id, row["source"], False)
                host.toggle_source(session.id, row["source"], True)
            before = set(host._measure_results)
            try:
                operations.register_deferred_measurement(host, session, prepared, result)
            except Rejected as exc:
                assert exc.code == "not_authorized"
            else:
                raise AssertionError("A revoked measurement was registered")
            assert before == set(host._measure_results)
            untouched = measure(host, other, row["page"], operation="scan_peaks", regions=args["regions"])
            assert untouched["measured"]["frame_count"] == 6
            operations.unregister_measurement(host, untouched["result_id"])
            times.append([i, finished, time.monotonic()])
    return times


def six_refs(host, session, row, repeat):
    from bandscope.builtin.agent import operations
    centers, raw, times = hexagon()
    expected = []
    for x, y in centers:
        expected.append(raw[x-2:x+3, y-2:y+3, 11:14, :].sum(axis=(0, 1, 2), dtype=np.float64))
    rows = []
    for i in range(repeat):
        def scan(index):
            x, y = centers[index]
            return measure(host, session, row["page"], operation="scan", units="index",
                           boxes=[[x-2, x+2, y-2, y+2]], ranges={"E": [11, 13]})["result_id"]

        refs = [scan(j) for j in range(6)]
        stale = refs[i % 2::2]
        for rid in stale:
            operations.unregister_measurement(host, rid)
        final, registered = [], []
        for j, rid in enumerate(refs):
            args = dict(result_id=rid, page_id=row["page"])
            checked = host.execute_tool("preview", args, session_id=session.id, record_call=False)
            if rid in stale:
                assert checked.get("reason") == "measurement_reference_missing", checked
                rejected = host.execute_tool("commit_result", dict(
                    args, artifact="slice_dos", request_id=f"stale-{i}-{j}", criterion="stale"),
                    session_id=session.id, record_call=False)
                assert not rejected["ok"] and rejected.get("reason") == "measurement_reference_missing"
                rid = scan(j)
            else:
                assert checked["ok"], checked
            curve = host._measure_results[rid]["curve"]
            np.testing.assert_array_equal(curve["x"], times)
            np.testing.assert_allclose(curve["y"], expected[j], rtol=1e-6, atol=1e-6)
            final.append(rid)
            write = dict(page_id=row["page"], result_id=rid, artifact="slice_dos",
                         request_id=f"scan-{i}-{j}", criterion="integrated counts per scan")
            saved = host.execute_tool("commit_result", write, session_id=session.id, record_call=False)
            assert saved["ok"], saved
            pid = saved["result_page_id"]
            registered.append(pid)
            page = host.workspace.get_page(pid)
            assert page.source_id == row["source"] and page.parent_page_id == row["page"]
            np.testing.assert_array_equal(page.provenance["params"]["measured_scan"]["y"], expected[j])
            replay = host.execute_tool("commit_result", write, session_id=session.id, record_call=False)
            assert replay == saved, replay
            operations.unregister_measurement(host, rid)
        assert len(set(final)) == 6 and len(set(refs) & set(final)) == 3
        assert len(set(registered)) == 6
        assert {p.page_id for p in host.workspace.list_pages(row["source"]) if p.parent_page_id} == set(registered)
        rows.append(dict(repeat=i, before=refs, expired=stale, after=final, registered=registered))
        for pid in registered:
            assert host.workspace.delete_page(pid).ok
    return rows


def calibration_race(host, kernel, sessions, row, repeat):
    from bandscope.builtin.calibration.snapshot import energy_zero_result
    calibration = kernel.active_instance("builtin.calibration").plugin.runtime
    page, source = row["page"], row["source"]
    data = host.data
    original = data.capture_view_data(page_id=page, scope="source_raw", include_source_transforms=False)
    identity = digest(original.array)
    events = []
    for i in range(repeat):
        initial = data.capture_view_data(page_id=page, scope="source_raw", include_source_transforms=False)
        tasks = [(sessions[j].id, f"zero-{i}-{j}") for j in (3, 4)]
        if i % 2:
            tasks.reverse()
        for sid, tid in tasks:
            host.conflicts.note_task_start(sid, tid, dict(page_id=page, source_id=source))
        candidate = [4, 6] if i % 2 == 0 else [6, 4]
        try:
            preview, metadata = energy_zero_result(initial, candidate[1], title="pending zero")
            previewed = time.monotonic()
            changes = []
            for (sid, tid), index in zip(tasks, candidate):
                receipt = host.execute_tool("run_plugin_action", dict(
                    tool_id="builtin.calibration:energy_zero", request_id=f"zero-{i}-{index}",
                    params=dict(page_id=page, zero_index=index)), session_id=sid, task_id=tid, record_call=False)
                changes.append(receipt)
            assert changes[0]["ok"], changes[0]
            assert not changes[1]["ok"] and changes[1].get("error_code") in ("conflict", "conflict_hold"), changes[1]
            stale = calibration._apply_result(preview, metadata, initial, source_id=source, page_id=page,
                                              activate=False, as_new_source=False, message="pending zero")
            assert not stale["ok"] and stale["code"] == "revision_conflict", stale
            fresh = data.capture_view_data(page_id=page, scope="source_raw", include_source_transforms=False)
            assert digest(fresh.array) == identity
            old = initial.axes[2].values
            np.testing.assert_allclose(fresh.axes[2].values, old-old[candidate[0]], rtol=1e-6, atol=1e-6)
            assert fresh.data_generation != initial.data_generation
            events.append(dict(tasks=tasks, selected=candidate[0], rejected=candidate[1], preview=previewed,
                               settled=time.monotonic(),
                               before=initial.data_generation, after=fresh.data_generation,
                               denied=changes[1].get("reason"), stale=stale["code"]))
        finally:
            for sid, tid in tasks:
                host.conflicts.note_task_end(sid, tid)
    return events


def mixed_tasks(host, app, sessions, rows, root, reverse=False, cycle=0):
    """Overlap two completed worker payloads with ten UI actions. UI dispatch stays sequential."""
    from bandscope.builtin.agent import operations
    from scipy.ndimage import gaussian_filter
    row, unrelated = rows
    page, source = row["page"], row["source"]
    ws = host.workspace
    before = {p.page_id for p in ws.list_pages()}
    name = ("reverse" if reverse else "normal") + f"-{cycle}"
    tasks = [f"mixed-{name}-{i}" for i in range(12)]
    for i, session in enumerate(sessions):
        target = row if i < 10 else unrelated
        if i >= 10:
            host.toggle_source(session.id, source, False)
            host.toggle_source(session.id, unrelated["source"], True)
        host.conflicts.note_task_start(session.id, tasks[i], {
            "source_id": target["source"], "page_id": target["page"]})
    export = root / name
    export.mkdir()
    host.set_export_directory(export)
    host.set_authorization_level("always")
    copies = [None]*4 + [ws.duplicate_page(page, open_view=False, activate=False).page_id]
    view = ws.open_page_in_new_view(copies[4], activate=False)
    assert view.ok
    original = host.data.capture_view_data(page_id=page, scope="source_raw", include_source_transforms=False)
    control = host.data.capture_view_data(page_id=unrelated["page"], scope="source_raw", include_source_transforms=False)
    report = dict(order=name, tasks=tasks, requests=[], waiting_workers=0)

    def action(i, tool, args):
        start = time.monotonic()
        request = tasks[i] + "-" + str(len(report["requests"]))
        result = host.execute_tool(tool, dict(args, request_id=request), session_id=sessions[i].id,
                                   task_id=tasks[i], record_call=False)
        report["requests"].append(dict(index=i, tool=tool, args=args, start=start, end=time.monotonic(),
                                       task=tasks[i], session=sessions[i].id, result=result))
        return result

    def plugin(i, tool, **params):
        return action(i, "run_plugin_action", dict(tool_id=tool, params=params))

    gate = threading.Event()
    ready = [threading.Event(), threading.Event()]

    def blocked(i, prepared):
        result = operations.compute_deferred_measurement(prepared)
        ready[i].set()
        if not gate.wait(45):
            raise TimeoutError("Delivery barrier not released")
        return result

    tasks_prepared = [operations.prepare_deferred_measurement(
        host, session, dict(page_id=unrelated["page"], operation="stats"))
        for session in sessions[10:]]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(blocked, i, task) for i, task in enumerate(tasks_prepared)]
        try:
            assert all(event.wait(15) for event in ready)
            report["waiting_workers"] = sum(future.running() for future in pending)
            for slot, actor in enumerate((0, 1, 2, 5)):
                duplicate = action(actor, "manage_view", dict(action="duplicate", page_id=page,
                                   open_view=actor == 5, activate=False))
                assert duplicate["ok"], duplicate
                copies[slot] = duplicate["page_id"]
            guarded_view = next(v.view_id for v in ws.list_views() if v.page_id == copies[3])
            guarded_close = action(8, "manage_view", dict(action="close", view_id=guarded_view))
            assert guarded_close.get("reason") == "view_in_use" and not guarded_close["executed"], guarded_close
            sigma = (.5, 1., 2.)
            denoised = {}
            for i in (reversed(range(3)) if reverse else range(3)):
                node = dict(method_id="builtin.denoise:gaussian", enabled=True,
                            params=dict.fromkeys(("sigma_kx", "sigma_ky", "sigma_e"), sigma[i]))
                receipt = plugin(i, "builtin.denoise.apply_pipeline", page_id=copies[i], nodes=[node], apply=True)
                assert receipt.get("ok"), receipt
                assert receipt["page_id"] == copies[i] and not receipt.get("forked_page")
                denoised[receipt["page_id"]] = sigma[i]
            assert len(denoised) == 3
            for i in ((4, 3) if reverse else (3, 4)):
                attempt = plugin(i, "builtin.calibration:energy_zero", page_id=page, zero_index=4 if i == 3 else 6)
                assert not attempt.get("ok") and attempt.get("error_code") in ("conflict", "conflict_hold"), attempt
            rotation = plugin(5, "builtin.display_controls:set_display_style", page_id=copies[3], rotation_deg=180.)
            target = next(v for v in ws.list_views() if v.page_id == page)
            selection = plugin(6, "builtin.crop_selection:add_selection", view_id=target.view_id,
                               page_id=page, revision=host.page_revision(page),
                               batch_bounds=[[-.8, .8, -.5, .5, -.02, .02]])
            new_id = page
            if selection.get("error_code") == "conflict_hold":
                assert not selection.get("executed")
                copy = action(6, "manage_view", dict(action="duplicate", page_id=page, activate=False))
                assert copy["ok"], copy
                report["choice"] = "isolate selection in a separate view"
                new_id = copy["page_id"]
                view_id = next(v.view_id for v in ws.list_views() if v.page_id == new_id)
                selection = plugin(6, "builtin.crop_selection:add_selection", view_id=view_id,
                                   page_id=new_id, revision=host.page_revision(new_id),
                                   batch_bounds=[[-.8, .8, -.5, .5, -.02, .02]])
            for role in ((8, 7) if reverse else (7, 8)):
                if role == 7:
                    renamed = action(7, "manage_view", dict(action="rename", page_id=copies[4], title="独立副本-" + name))
                else:
                    closed = action(8, "manage_view", dict(action="close", view_id=view.view_id))
            assert renamed.get("page_id") == copies[4] and not renamed.get("forked_page")
            reopen = action(7, "manage_view", dict(action="open", page_id=copies[4], activate=False))
            assert reopen.get("reason") == "view_closed_during_task" and not reopen["executed"], reopen
            saved = plugin(9, "builtin.calibration:export_calibrated", page_id=page, path="reference.npz")
            for label, step in zip(("rotate", "select", "rename", "close", "export"),
                                   (rotation, selection, renamed, closed, saved)):
                assert step["ok"] and step.get("result", {}).get("ok", True), (label, step)
            np.testing.assert_allclose(selection["result"]["bounds"], [[-.8, .8, -.5, .5, -.02, .02]], atol=1e-6)
            assert ws.get_page(renamed["page_id"]).title == "独立副本-" + name
            assert not any(v.view_id == view.view_id for v in ws.list_views())
            assert any(v.view_id == guarded_view for v in ws.list_views())
            assert {p.page_id for p in ws.list_pages()} == before | set(copies) | {new_id}
            with np.load(export / "reference.npz") as actual:
                np.testing.assert_array_equal(actual["sample"], original.array)
                np.testing.assert_allclose(actual["E"], original.axes[2].values, atol=1e-6)
            report["export_sha256"] = hashlib.sha256((export / "reference.npz").read_bytes()).hexdigest()
            rotated = operations.prepare_deferred_measurement(host, sessions[5], {
                "page_id": rotation["page_id"], "operation": "stats"})
            data = rotated.view.data
            np.testing.assert_array_equal(data, original.array[::-1, ::-1, :])
            for (_role, coordinates), axis in zip(rotated.view.ordered, original.axes):
                np.testing.assert_allclose(coordinates, axis.values, atol=1e-6)
            report["rotated_corners"] = [float(data[x, y, 0]) for x in (0, -1) for y in (0, -1)]
            deadline = time.monotonic()+10
            while denoised and time.monotonic() < deadline:
                app.processEvents()
                for pid, value in tuple(denoised.items()):
                    snap = host.data.capture_view_data(page_id=pid, scope="source_raw")
                    if snap.metadata.get("applied_source_transforms"):
                        np.testing.assert_allclose(snap.array, gaussian_filter(original.array, value), atol=1e-6, rtol=1e-6)
                        del denoised[pid]
                time.sleep(.01)
            assert not denoised, denoised
            gate.set()
            for i, future in enumerate(pending):
                result = operations.register_deferred_measurement(
                    host, sessions[10+i], tasks_prepared[i], future.result())
                assert result["measured"]["count"] == control.array.size
                np.testing.assert_allclose(result["measured"]["mean"], control.array.mean(dtype=np.float64))
                report["requests"].append(dict(index=i+10, task=tasks[i+10], session=sessions[10+i].id, result=result))
                operations.unregister_measurement(host, result["result_id"])
        finally:
            gate.set()
            for i, session in enumerate(sessions):
                host.conflicts.note_task_end(session.id, tasks[i])
    for s in sessions[10:]:
        host.toggle_source(s.id, unrelated["source"], False)
        host.toggle_source(s.id, source, True)
    host.set_authorization_level("auto")
    for pid in reversed([p.page_id for p in ws.list_pages() if p.page_id not in before]):
        if ws.get_page(pid) is not None:
            assert ws.delete_page(pid).ok
    assert {p.page_id for p in ws.list_pages()} == before
    return report


def real_reference(host, session, path, reference):
    """Only offline, with fixed historical windows. No dialog, profile, or HTTP."""
    loaded = host.shell.execute_command("builtin.data.load_source", path=str(path.resolve()), auto_open=False)
    assert loaded.ok and loaded.result.ok
    sid = loaded.result.source_id
    page = host.workspace.create_page("builtin:home", source_id=sid, title="Local", params={},
                                      open_view=False, activate=False)
    assert page.ok
    host.toggle_source(session.id, sid, True)
    verified = []
    for area in reference["references"]:
        result = measure(host, session, page.page_id, operation="scan", units="index",
                         boxes=[area["bounds"]], ranges={"E": [100, 110]})
        checks = result["measured"]["checks"]
        np.testing.assert_array_equal([v["coordinate"] for v in checks], reference["times"])
        actual = [v["total"] for v in checks]
        np.testing.assert_allclose(actual, area["sums"], atol=1e-6, rtol=1e-6)
        verified.append(dict(result_id=result["result_id"], frames=len(actual),
                             max_error=float(np.max(np.abs(np.array(actual)-area["sums"])))))
    return verified


def run(args):
    os.environ["BANDSCOPE_SMOKE"] = "1"
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.kernel.lifecycle import KernelRuntime
    app = QApplication.instance() or QApplication([])
    report = dict(mode="controlled_replay", start=time.time(), repeats=args.repeats)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        settings = root / "kernel/settings"
        settings.mkdir(parents=True)
        (settings / "builtin.data.json").write_text(json.dumps({"derived_root": str(root/"derived")}))
        kernel = KernelRuntime(data_root=settings.parent, load_external_plugins=False)
        try:
            boot = kernel.boot()
            assert boot.ok and boot.healthy
            host = kernel.active_instance("builtin.agent").plugin.runtime
            host.set_authorization_level("auto")
            sessions = [host.create_session(f"offline-{i}", activate=False) for i in range(12)]
            report["sessions"] = [s.id for s in sessions]
            if not args.wse or args.also_synthetic:
                for case in ("02", "03", "04"):
                    rows = setup(app, kernel, root / case, case, False)
                    report[case] = dict(inputs=rows)
                    for session in sessions:
                        host.toggle_source(session.id, rows[0]["source"], True)
                    if case == "02":
                        report[case]["stale_refs"] = six_refs(host, sessions[0], rows[0], args.repeats)
                    elif case == "03":
                        for reverse in (False, True):
                            key = "revoke_before_wait" if reverse else "revoke_after_finish"
                            report[case][key] = revoke_at_delivery(
                                host, sessions[0], rows[0], sessions[1], args.repeats, reverse)
                    else:
                        report[case]["mixed"] = [mixed_tasks(host, app, sessions, rows, root, order, cycle)
                                                 for cycle in range(args.mixed) for order in (False, True)]
                        report[case]["zero"] = calibration_race(host, kernel, sessions, rows[0], args.repeats)
                    print(case, "ok", flush=True)
                    for session in sessions:
                        host.toggle_source(session.id, rows[0]["source"], False)
                    for src in rows:
                        host.data.unload_source(src["source"])
                    app.processEvents()
            if args.wse:
                report["wse_fixed_boxes"] = real_reference(
                    host, sessions[0], args.wse, json.loads(args.reference.read_text(encoding="utf8")))
            report["ok"] = True
        finally:
            report["end"] = time.time()
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
            kernel.shutdown()
            app.processEvents()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--repeats", type=int, default=100)
    p.add_argument("--mixed", type=int, default=1)
    p.add_argument("--wse", type=Path)
    p.add_argument("--reference", type=Path)
    p.add_argument("--also-synthetic", action="store_true")
    p.add_argument("--grade", type=Path, nargs="*")
    args = p.parse_args()
    if args.output.exists() or args.repeats < 1 or (args.wse and not args.reference):
        p.error("Use a new output path, positive repeat count, and matching offline reference")
    run(args)
    if args.grade:
        from .science_checks import grade
        for directory in args.grade:
            grade(directory)
