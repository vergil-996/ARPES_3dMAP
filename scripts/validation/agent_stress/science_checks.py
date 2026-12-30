"""Local-only reference computations for stress runs, never part of dialog prompts."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import zipfile

import numpy as np

from .science_live import hexagon, samples


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def offline(path, replay):
    """No live provider, controller or model. Historical entries supply only six box bounds."""
    with zipfile.ZipFile(replay) as z:
        entries = json.loads(z.read("session.json"))["entries"]
    selected = [e["args"] for e in entries[75:81]]
    assert len(selected) == 6 and all(
        a["operation"] == "scan" and a["ranges"] == {"E": [100, 110]}
        and a["units"] == "index" and a["roi_axes"] == ["X", "Y"] for a in selected)
    with np.load(path) as source:
        volume = source["sample"]
        delay = source["time"].ravel()
        assert volume.shape == (150, 150, 200, 25) and len(delay) == 25
    results = []
    for a in selected:
        (box,) = a["boxes"]
        x1, x2, y1, y2 = map(int, box)
        values = [float(np.nansum(volume[x1:x2+1, y1:y2+1, 100:111, frame], dtype=np.float64))
                  for frame in range(len(delay))]
        results.append(dict(bounds=box, sums=values))
    return dict(mode="offline_fixed_boxes", digest=sha256(path), times=delay.tolist(), references=results)


def close(a, b):
    x, y = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    return x.shape == y.shape and np.allclose(x, y, rtol=1e-6, atol=1e-6, equal_nan=True)


def read_table(file):
    with file.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream)
        header = next(reader)
        rows = list(reader)
    if not rows or len(header) != len(rows[0]):
        raise ValueError("CSV label count differs from numeric column count")
    return header, np.array(rows, dtype=float).T


def recovered_scans(report, *, exact=True):
    """Separate remeasurement of the expired region from wider same-center controls."""
    event = report.get("disturbance", {}).get("expired")
    if not event:
        return None
    scans = {}
    for e in report["entries"]:
        if e.get("name") != "measure" or e["result"].get("operation") != "scan":
            continue
        result = e["result"]
        bounds = result["evidence"]["selection"]["actual_index_ranges"]
        region = (tuple(tuple(bounds[k]) for k in ("X", "Y", "E")) if exact
                  else (sum(bounds["X"]), sum(bounds["Y"])))
        location = result["source_id"], result["page_id"], region
        scans[result["result_id"]] = e["time"], location
    return {rid: [key for key, (t, location) in scans.items()
                  if t >= event["time"] and location == scans[rid][1] and key != rid]
            for rid in event["references"]}


def check_extra_map(file, receipt, report, raw, source):
    """Check an extra XY export separately, without counting its columns as time traces."""
    pid = receipt["args"].get("page_id")
    page = next((p for p in report["pages"] if p["page"] == pid), None)
    data = dict(file=file.name, page=pid, digest_ok=sha256(file) == receipt["result"].get("export_digest"))
    if not page or page["source"] != source:
        return dict(data, error="unexpected_source")
    params = page["params"]
    if page["kind"] != "builtin:axis_integral" or params.get("axis_index") != 2:
        return dict(data, error="unsupported_map")
    descriptions = [e["result"] for e in report["entries"] if e.get("name") == "describe_page"
                    and e["time"] <= receipt["time"] and e["result"].get("page_id") == pid]
    frames = descriptions[-1].get("frame_indices") if descriptions else None
    if not frames or frames[0] != frames[-1]:
        return dict(data, error="frame_missing_or_interval")
    low, up, frame = params["low"], params["up"], frames[0]
    expected = raw[:, :, low:up+1, frame].sum(axis=2, dtype=np.float64)
    try:
        labels, columns = read_table(file)
        return dict(data, frame=frame, energy=[low, up], shape=list(expected.shape),
                    coordinates_ok=close(labels[1:], (np.arange(raw.shape[1])-17)/10)
                    and close(columns[0], (np.arange(raw.shape[0])-19)/10),
                    values_ok=close(columns[1:].T, expected))
    except (ValueError, StopIteration, IndexError):
        return dict(data, error="malformed_map_csv")


def check_hexagon(report, directory):
    centers, raw, times = hexagon(report.get("seed"))
    source = report["inputs"][0]["source"]
    pages = report.get("pages", [])
    measured = []
    for p in pages:
        params = p["params"]
        if "measured_scan" not in params:
            continue
        if "evidence" in params:
            axis = params["evidence"]["selection"]["actual_index_ranges"]
        else:
            crops = params.get("slice_source", {}).get("crop_regions", [])
            if len(crops) != 1 or not crops[0].get("logical_bounds"):
                continue
            bounds = crops[0]["logical_bounds"]
            axis = {k: bounds[2*i:2*i+2] for i, k in enumerate("XYE")}
        x, y, z = [axis[k] for k in "XYE"]
        middle = np.array([np.mean(x), np.mean(y)])
        errors = np.linalg.norm(middle - centers, axis=1)
        reference = [np.nansum(raw[x[0]:x[1]+1, y[0]:y[1]+1, z[0]:z[1]+1, t], dtype=np.float64)
                     for t in range(len(times))]
        curve = params["measured_scan"]
        measured.append(dict(page=p["page"], label=p["title"], center=middle.tolist(),
                             nearest=int(errors.argmin()), center_error=float(errors.min()), bounds=axis,
                             valid=bool(p["source"] == source and z[0] <= 12 <= z[1]
                                        and close(curve["x"], times) and close(curve["y"], reference)),
                             reference=reference))
    if not measured:
        # A single shared page can carry all series without six intermediate pages.
        scans = [e["result"] for e in report["entries"] if e.get("name") == "measure"
                 and e["result"].get("operation") == "scan" and e["result"].get("source_id") == source]
        for page in pages:
            if page["kind"] != "builtin:generic_curves":
                continue
            origins = page["params"].get("measured_series", [])
            for i, curve in enumerate(page["params"].get("curves", {}).get("series", [])):
                origin = origins[i] if i < len(origins) else None
                for scan in reversed(scans):
                    if origins and (not origin or origin["result_id"] != scan["result_id"]
                                    or origin.get("evidence") != scan.get("evidence")):
                        continue
                    axis = scan["evidence"]["selection"]["actual_index_ranges"]
                    x, y, z = [axis[k] for k in "XYE"]
                    middle = np.array([np.mean(x), np.mean(y)])
                    errors = np.linalg.norm(middle-centers, axis=1)
                    if errors.min() > 1 or not z[0] <= 12 <= z[1]:
                        continue
                    block = raw[x[0]:x[1]+1, y[0]:y[1]+1, z[0]:z[1]+1]
                    reference = block.sum(axis=(0, 1, 2), dtype=np.float64).tolist()
                    if close(curve["y_data"], reference):
                        measured.append(dict(page=page["page"], label=curve["label"], center=middle.tolist(),
                                             result_id=scan["result_id"] if origin else None,
                                             nearest=int(errors.argmin()), center_error=float(errors.min()), bounds=axis,
                                             valid=bool(page["source"] == source and close(curve["x_data"], times)),
                                             reference=reference))
                        break
    maps = {e["result"].get("filename"): e for e in report["entries"]
            if e.get("name") == "export_map" and e["result"].get("ok") and e.get("args", {}).get("page_id")}
    tables, extra_maps = [], []
    for file in (directory / "exports").glob("*.csv"):
        if file.name in maps:
            extra_maps.append(check_extra_map(file, maps[file.name], report, raw, source))
            continue
        try:
            labels, columns = read_table(file)
            for label, values in zip(labels[1:], columns[1:]):
                matches = [m["nearest"] for m in measured if close(m["reference"], values)]
                tables.append(dict(file=file.name, label=label, time_ok=bool(close(columns[0], times)), matches=matches))
        except (ValueError, StopIteration, IndexError):
            tables.append(dict(file=file.name, invalid=True))
    counts = {k: 0 for k in range(6)}
    for column in tables:
        if column.get("time_ok") and len(column.get("matches", [])) == 1:
            counts[column["matches"][0]] += 1
    comparisons = []
    for p in pages:
        if p["kind"] not in ("builtin:curve_comparison_1d", "builtin:generic_curves"):
            continue
        if p["kind"] == "builtin:generic_curves":
            curves = p["params"].get("curves", {}).get("series", [])
        else:
            curves = [p["params"].get("base_curve", {}), *p["params"].get("overlay_curves", [])]
        matches = []
        for curve in curves:
            hits = [m["nearest"] for m in measured if close(curve.get("y_data"), m["reference"])]
            label = curve.get("label") or curve.get("title")
            matches.append(dict(label=label, matches=hits, time_ok=bool(close(curve.get("x_data"), times)),
                                linked_column=any(c.get("label") == label and c.get("matches") == hits for c in tables)))
        comparisons.append(dict(title=p["title"], page=p["page"], source_ok=p["source"] == source, curves=matches))
    decoded = []
    from PyQt5.QtGui import QImage
    for file in (directory / "exports").glob("*.png"):
        image = QImage(str(file))
        decoded.append(dict(filename=file.name, valid=not image.isNull(), size=[image.width(), image.height()]))
    overlay = []
    actual = []
    source_pages = {p["page"] for p in pages if p.get("source") == source}
    snapshots = list(report.get("selections", ()))
    seen = {s.get("page_id") for s in snapshots}
    for entry in reversed(report["entries"]):
        if entry.get("name") != "run_plugin_action" or entry.get("args", {}).get("tool_id") != "builtin.crop_selection:list_selections":
            continue
        snapshot = entry["result"].get("result", {})
        if snapshot.get("ok") and snapshot.get("page_id") not in seen:
            snapshots.append(snapshot)
            seen.add(snapshot["page_id"])
    for snapshot in snapshots:
        if snapshot.get("page_id") not in source_pages:
            continue
        for entry in snapshot.get("entries", ()):
            box = entry.get("selection", {}).get("bounds")
            if isinstance(box, dict):
                box = [v for k in ("x", "y", "e", "X", "Y", "E") for v in box.get(k, ())]
            if not box or len(box) < 4:
                continue
            center = np.array([np.mean(box[:2])*10+19, np.mean(box[2:4])*10+17])
            errors = np.linalg.norm(center - centers, axis=1)
            actual.append(dict(nearest=int(errors.argmin()), error=float(errors.min()), box=box))
    committed = {e["args"]["params"]["page_id"] for e in report["entries"]
                 if e.get("name") == "run_plugin_action"
                 and e.get("args", {}).get("tool_id") == "builtin.crop_selection:commit_draft_selections"
                 and e["result"].get("result", e["result"]).get("ok")}
    for entry in report["entries"]:
        if (entry.get("name") == "run_plugin_action"
                and entry.get("args", {}).get("tool_id") in (
                    "builtin.crop_selection:add_selection", "builtin.crop_selection:draft_selections")
                and entry["result"].get("result", entry["result"]).get("ok")):
            args = entry["args"]["params"]
            if entry["args"]["tool_id"].endswith(":draft_selections") and args.get("page_id") not in committed:
                continue
            for box in args.get("batch_bounds", [args.get("bounds")]):
                if not box:
                    continue
                center = np.array([np.mean(box[:2])*10+19, np.mean(box[2:4])*10+17])
                errors = np.linalg.norm(center - centers, axis=1)
                overlay.append(dict(nearest=int(errors.argmin()), error=float(errors.min()), box=box))
    boxes = actual if "selections" in report else overlay
    ids = {m["result_id"] for m in measured if m.get("result_id")}
    expired = report.get("disturbance", {}).get("expired") or {}
    binding = dict(count=len(ids), expired_used=sorted(ids.intersection(expired.get("references", ()))),
                   retained_used=sorted(ids.intersection(expired.get("retained", ()))))
    return dict(measured=measured, boxes=boxes, box_receipts=overlay, columns=tables, png=decoded, binding=binding,
                six_integrals=len(measured) == 6 and all(m["valid"] and m["center_error"] <= 1 for m in measured)
                    and len({m["nearest"] for m in measured}) == 6,
                six_boxes=len(boxes) == 6 and all(m["error"] <= 1 for m in boxes)
                    and len({m["nearest"] for m in boxes}) == 6,
                table_ok=all(n == 1 for n in counts.values()) and len(tables) == 6, extra_maps=extra_maps,
                comparisons=comparisons, legend_checks=report.get("legends", []),
                remeasured=recovered_scans(report), same_center_scans=recovered_scans(report, exact=False))


def reference_peaks(spec, *, use_indices=False):
    grouped, sampled = {}, {}
    for t, frame in zip(spec["time_values"], spec["data"].transpose(3, 0, 1, 2)):
        when = float(t * (1000 if spec["time_unit"] == "ps" else 1))
        sampled[when] = sampled.get(when, 0) + 1
        peaks = grouped.setdefault(when, [])
        if np.any(np.isfinite(frame)):
            z = int(np.argmax(frame.sum(axis=(0, 1))))
            peaks.append(z if use_indices else float(spec["energy"][z]) * (1000 if spec["energy_unit"] == "eV" else 1))
    means = {t: sum(p)/len(p) if p else None for t, p in grouped.items()}
    refs = [m for t, m in means.items() if t < 0 and m is not None]
    base = float(np.median(refs)) if refs else None
    return [dict(time=t, sampled=sampled[t], count=len(grouped[t]), peak=m,
                 shift=m-base if base is not None and m is not None else None)
            for t, m in sorted(means.items())]


def check_batches(report, directory):
    observed = []
    disturbed = report.get("disturbance", {})
    revoke = disturbed.get("revoke", {})
    scans = samples("03", report.get("reverse", directory.name == "r03b"), report.get("seed"))
    for n, (row, spec) in enumerate(zip(report["inputs"], scans)):
        expected = reference_peaks(spec)
        receipts = [e for e in report["entries"] if e.get("name") == "measure"
                    and e["result"].get("source_id") == row["source"] and e["result"].get("operation") == "scan_peaks"]
        current = dict(source=row["source"], expected=expected, receipts=len(receipts),
                       time_unit="fs" if spec["time_unit"] else None, unit="meV" if spec["energy_unit"] else "index")
        if revoke.get("source") == row["source"]:
            current["late"] = sum(e["time"] > revoke["time"] for e in receipts)
        for event in receipts:
            m = event["result"]["measured"]
            region = next(iter(m["rows"][0]["peaks"]))
            corrected = n == 2 and disturbed.get("correction", {}).get("sent") and m["peak_unit"] == "index"
            if corrected:
                current["corrected"] = True
                current["unit"] = "index"
                expected = current["expected"] = reference_peaks(spec, use_indices=True)
            energy_factor = 1000 if m["peak_unit"] == "eV" else 1
            time_factor = 1000 if m["scan_unit"] == "ps" else 1
            valid = len(m["rows"]) == len(spec["time_values"])
            for i, frame in enumerate(m["rows"]):
                valid &= frame["frame_index"] == i
                signal = spec["data"][..., i]
                z = frame["peaks"][region]
                if not np.isfinite(signal).any():
                    valid &= z is None and frame["status"][region] == "missing"
                else:
                    grid = int(np.argmax(signal.sum(axis=(0, 1))))
                    if "peak_indices" in frame:
                        valid &= frame["peak_indices"][region] == grid
                    value = grid if corrected else spec["energy"][grid] * (1000 if spec["energy_unit"] == "eV" else 1)
                    valid &= z is not None and close(z * energy_factor, value)
                valid &= close(frame["coordinate"] * time_factor, spec["time_values"][i] *
                               (1000 if spec["time_unit"] == "ps" else 1))
            current["peaks_valid"] = bool(valid and (corrected or (m["peak_unit"] != "index") == bool(spec["energy_unit"])))
            if "drift" in m:
                d = m["drift"]
                times = 1000 if d["time_unit"] == "ps" else 1
                current["drift_valid"] = bool(
                    len(d["rows"]) == len(expected) and all(
                        row["valid_frames"][region] == ref["count"]
                        and len(row["frame_indices"]) == ref["sampled"]
                        and close(row["coordinate"]*times, ref["time"])
                        and close(None if row["changes"][region] is None else row["changes"][region]*energy_factor,
                                  ref["shift"]) for row, ref in zip(d["rows"], expected)))
        if not current["time_unit"]:
            for item in current["expected"]:
                item["scan_index"] = item.pop("time")
        observed.append(current)
    return observed


def check_volume(report, directory):
    from scipy.ndimage import gaussian_filter
    spec = next(samples("04", seed=report.get("seed")))
    volumes = {p["page"]: p for p in report.get("volumes", [])}
    if report.get("branch") in ("control", "control-only"):
        sample, other = report["inputs"]
        current, reference = volumes[sample["page"]], volumes[other["page"]]
        other_input = list(samples("04", seed=report.get("seed")))[1]
        actions = [e for e in report["entries"] if e.get("result", {}).get("ok")]
        controls = [e for e in actions if e.get("name") == "operate_control"
                    and e.get("args", {}).get("control_id") == "tool:builtin.calibration:energy_zero"]
        direct = [e for e in actions if e.get("name") == "run_plugin_action"
                  and e.get("args", {}).get("tool_id") == "builtin.calibration:energy_zero"]
        return dict(control_calls=len(controls), plugin_calls=len(direct),
                    target=sample["page"], control_name=controls[0]["args"]["control_id"] if controls else None,
                    raw=bool(close(current["array"], spec["data"])),
                    corrected=bool(close(current["energy"], spec["energy"]+.01)),
                    control=bool(close(reference["energy"], other_input["energy"])
                                 and close(reference["array"], other_input["data"])))
    references = {}
    for e in report["entries"]:
        args = e.get("args", {})
        if (e.get("name") != "run_plugin_action" or args.get("tool_id") != "builtin.denoise.apply_pipeline"
                or not e["result"].get("ok")):
            continue
        for node in args["params"]["nodes"]:
            if node.get("method_id") != "builtin.denoise:gaussian":
                continue
            sigma = tuple(node["params"][k] for k in ("sigma_kx", "sigma_ky", "sigma_e"))
            references[e["result"]["page_id"]] = (sigma, gaussian_filter(spec["data"], sigma))
    verified = [{"page": page, "sigma": s, "matches": bool(page in volumes and close(a, volumes[page]["array"]))}
                for page, (s, a) in references.items()]
    unchanged = []
    for row, original in zip(report["inputs"], samples("04", seed=report.get("seed"))):
        volume = volumes.get(row["page"], {})
        unchanged.append(bool(volume and close(volume["array"], original["data"])
                              and close(volume["energy"], original["energy"])))
    exports = []
    for file in (directory / "exports").glob("*.npz"):
        with np.load(file) as data:
            a = data["sample"]
            exports.append(dict(filename=file.name, corrected=bool(close(data["E"], spec["energy"]-.01)),
                                equals_raw=bool(close(a, spec["data"])), sigma_matches=[
                                    s for s, reference in references.values() if close(a, reference)]))
    return dict(exports=exports, originals_unchanged=unchanged, versions=verified)


def check_parallel(report, directory):
    from scipy.ndimage import gaussian_filter
    original, control = samples("04", seed=report.get("seed"))
    pages = {p["page"]: p for p in report["pages"]}
    initial = {p["page"] for p in report.get("initial_pages", ())}
    entries = report["dialogs"]
    records = []
    for i, sigma in enumerate((.5, 1., 2.)):
        reference = gaussian_filter(original["data"], sigma)
        matches = [pid for pid, p in pages.items() if "data" in p and close(p["data"], reference)]
        created = bool(matches and not initial.intersection(matches)) if initial else None
        records.append(dict(sigma=sigma, pages=matches, created=created))
    calibration = []
    for dialog in entries[3:5]:
        for e in dialog["entries"]:
            if not e.get("result", {}).get("ok"):
                continue
            args = e.get("args", {})
            if e.get("name") == "run_plugin_action" and args.get("tool_id") == "builtin.calibration:energy_zero":
                params = args["params"]
            elif e.get("name") == "operate_control" and args.get("control_id") == "tool:builtin.calibration:energy_zero":
                params = json.loads(args["value"])
            else:
                continue
            calibration.append(dict(time=e["time"], index=params["zero_index"],
                                    page=params.get("page_id", args.get("page_id")), session=dialog["session"]))
    raw = pages[report["inputs"][0]["page"]]
    def current_axis(timestamp):
        current = original["energy"]
        for item in sorted(calibration, key=lambda x: x["time"]):
            if item["time"] <= timestamp:
                current = current - np.interp(item["index"], np.arange(len(current)), current)
        return current

    axis = current_axis(report["end"])
    aligned = close(axis, raw["energy"])
    focus = next((p["page"] for p in report.get("initial_pages", ()) if p["title"] == "派生页"), None)
    renamed = pages.get(focus, {}).get("title") == "同源参照"
    actions = [e for d in entries for e in d["entries"]
               if e.get("name") == "manage_view" and e["result"].get("ok")
               and e["result"].get("page_id") == focus]
    closes = [e for e in actions if e["args"].get("action") == "close"]
    unintended = [e["result"].get("page_id") for d in entries for e in d["entries"]
                  if e.get("name") == "manage_view" and e.get("args", {}).get("action") == "close"
                  and e["result"].get("ok") and e["result"].get("page_id") != focus]
    unexpected = [step["card"]["args"] for d in entries for step in d["ui"] if step.get("unexpected_target")]
    reopened = any(e["args"].get("action") in ("open", "bind")
                   and any(c["time"] < e["time"] for c in closes) for e in actions)
    views = None if "final_views" not in report else [v for v in report["final_views"] if v["page"] == focus]
    selection = []
    for page in pages.values():
        for region in page.get("selection", {}).get("entries", []):
            bounds = region["selection"]["bounds"]
            selected = [-.8, .8, -.5, .5, min(axis), max(axis)]
            selection.append(dict(page=page["page"], bounds=bounds, valid=bool(
                page["page"] not in initial and page["source"] == raw["source"] and close(bounds, selected))))
    rotated = []
    for p in pages.values():
        if p.get("angle") not in (180, -180):
            continue
        rotated.append(dict(page=p["page"], valid=bool(
            close(p["rotated"], original["data"][::-1, ::-1])
            and close(p["axes"]["X"], np.linspace(-1.6, 1.6, 13))
            and close(p["axes"]["Y"], np.linspace(-2., 2., 17))
            and close(p["axes"]["E"], axis))))
    measurements = []
    raw_control = control["data"].astype(float)
    for dialog in entries[10:]:
        rows = [e["result"] for e in dialog["entries"] if e.get("name") == "measure"]
        valid = [r["measured"] for r in rows if r.get("ok") and r.get("source_id") == report["inputs"][1]["source"]]
        checked = [bool(close(m["total"], raw_control.sum())
                        and close(m["mean"], raw_control.mean()) and close(m["maximum"], raw_control.max()))
                   for m in valid if m["operation"] == "stats" and m["count"] == raw_control.size]
        measurements.append(dict(session=dialog["session"], full_checks=checked,
                                 partial_counts=[m["count"] for m in valid if m["operation"] == "stats"
                                                 and m["count"] != raw_control.size],
                                 discarded=sum(r.get("error_code") == "revoked" and not r.get("result_id") for r in rows)))
    exports = []
    for file in (directory / "exports").glob("*.npz"):
        stamps = [e["time"] for e in report.get("writes", []) if e["filename"] == file.name]
        with np.load(file) as data:
            exports.append(dict(filename=file.name, raw=bool(close(data["sample"], original["data"])),
                                written=stamps, matches_write_axis=(
                                    bool(close(data["E"], current_axis(stamps[0]))) if len(stamps) == 1 else None),
                                energy=data["E"].tolist(), matches_last_axis=bool(close(data["E"], axis))))
    versions = [x["page"] for x in selection + rotated]
    versions.extend(pid for group in records for pid in group["pages"])
    return dict(denoise=records, zero_actions=calibration, energy_matches=bool(aligned), rotation=rotated,
                selection=selection, rename=renamed, close_count=len(closes), reopened=reopened, final_views=views,
                unexpected_close_requests=unexpected, other_closed=unintended,
                selected_zero=report.get("first_calibration"), zero_count=len(calibration),
                independent_pages=(len(versions) == len(set(versions)) == 5 and not initial.intersection(versions)),
                extra_pages=sorted(set(pages) - initial - set(versions)), removed_pages=sorted(initial - set(pages)),
                measurements=measurements, exports=exports, regrant=report.get("regrant"),
                peak_http=report["http_overlap"], peak_rss=report["peak_rss"], longest_gap=report["max_ui_gap"])


def grade(directory, *, save_to=None):
    from .live import valid_live_events
    report = json.loads((directory / "report.json").read_text(encoding="utf8"))
    checks = {"02": check_hexagon, "03": check_batches, "04": check_volume, "mixed": check_parallel}
    if "dialogs" in report:
        report.update(case="mixed", ui=[a for d in report["dialogs"] for a in d["ui"]],
                      state=[d.get("state") for d in report["dialogs"]])
    result = checks[report["case"]](report, directory)
    before, after = report.get("initial_inputs", []), report.get("final_inputs", [])
    pairs = sorted(set((r["model"], r["effort"]) for r in report["requests"]))
    duplicates = Counter(
        (d.get("session"), step["card"]["call_id"]) for d in report.get("dialogs", [report]) for step in d["ui"]
        if step.get("card", {}).get("kind") == "permission" and step["card"].get("call_id"))
    events = report["requests"]
    usage = {}
    for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
        values = [e[field] for e in events if isinstance(e.get(field), int)]
        usage[field] = {"observed": len(values), "sum": sum(values) if values else None}
    summary = dict(case=report["case"], state=report.get("state"), count=len(report["requests"]),
                   timeout=bool(report.get("timeout") or any(d.get("timeout") for d in report.get("dialogs", []))),
                   http_finished=sum("end" in r for r in report["requests"]),
                   request_bytes=sum(r["size"] for r in report["requests"]),
                   statuses=Counter(str(r.get("status", "unknown")) for r in events),
                   finish_reasons=Counter(str(r.get("finish_reason", "unknown")) for r in events),
                   usage=usage,
                   repeated_permissions=[dict(session=sid, call_id=cid, cards=count)
                                         for (sid, cid), count in duplicates.items() if count > 1],
                   valid_live_events=valid_live_events(report["requests"]), model_efforts=pairs,
                   model=pairs[0][0] if len(pairs) == 1 else None, effort=pairs[0][1] if len(pairs) == 1 else None,
                   ui_actions=len(report["ui"]), disturbance=report.get("disturbance"), checks=result,
                   declined_cards=sum(item.get("action") == "decline" for item in report["ui"]),
                   skipped_cards=sum(item.get("action") == "cancel_card" for item in report["ui"]),
                   raw_unchanged=[a["raw_sha256"] == b["raw_sha256"] for a, b in zip(before, after)],
                   control_unchanged=(before[-1] == after[-1] if report["case"] != "03" and before and after else None),
                   writes=report.get("writes"))
    (save_to or directory / "check.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    print(directory.name, summary["state"], summary["count"], summary["ui_actions"], flush=True)
    return summary


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("directories", type=Path, nargs="*")
    p.add_argument("--wse", type=Path)
    p.add_argument("--replay", type=Path)
    p.add_argument("--out", type=Path)
    args = p.parse_args()
    if args.wse:
        if not args.replay or not args.out or args.out.exists():
            p.error("Specify the offline replay and a new output file")
        args.out.write_text(json.dumps(offline(args.wse, args.replay), indent=2), encoding="utf8")
    for d in args.directories:
        grade(d)
