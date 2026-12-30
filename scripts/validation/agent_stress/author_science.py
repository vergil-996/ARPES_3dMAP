"""Six pre-existing boxes on a synthetic delay scan. Use the ordinary chat and scope menu."""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest.mock import patch

import numpy as np

from .author import existing, host, http_intervals, observations, operator_question, respond, review, save, snapshot, turn

REQUEST = "这次先算一次就好。把每个框内的谱扣掉等宽背景，按扣背景后的总计数归一化，标出累计强度第一次达到一半的能量，做一张随延迟变化的图。"
DETAILS = ("只做这次计算。每个框用紧邻右侧、沿横轴正方向同宽同高的区域作背景，逐能量相减后先把负值截为零，"
           "按能量从低到高累计，第一次达到一半取该采样点，全零谱留空。六框分别比较，全部延迟画在同一张图上。")
MAKE = "这很有用，帮我做成一个插件，以后我框选就能点按钮比较六个区域，能显示曲线、导出表格。让我先试，别安装"


def sample(h, root, seed, *, new=False):
    rng = np.random.default_rng(seed)
    signal = rng.integers(0, 20, size=(6, 3, 5)).astype(float)
    signal[0, :, 0] = [8., 12., 12.]
    signal[2, :, 3] = [0., 1., 2.]
    raw = np.full((24, 2, 3, 5), 2., float)
    e = np.array([20., 0., -10.])
    t = np.array([-70., -10., 0., 40., 110.])
    bounds = []
    for i in range(6):
        raw[4*i:4*i+2] = signal[i]
        bounds.append([4*i, 4*i+1, 0, 1, -10, 20])
    path = root / f"delay-{seed}.npz"
    np.savez(path, sample=raw, kx=np.arange(24), ky=[0., 1.], E=e, time=t,
             axis_mapping_version=1, axis_order=["X", "Y", "E", "T"],
             kx_unit=["Å⁻¹"], ky_unit=["Å⁻¹"], E_unit=["meV"], time_unit=["fs"])
    data = h.kernel.services.lookup("core.data")
    ws = h.kernel.services.lookup("core.workspace")
    loaded = data.load_source(str(path), display_name="第二次延迟扫描" if new else "延迟扫描",
                              activate=True, auto_open=False)
    assert loaded.ok, loaded
    home = ws.create_page("builtin:home", source_id=loaded.source_id, params={"frame_index": 0},
                          open_view=True, activate=True)
    assert home.ok, home
    snap = data.capture_view_data(page_id=home.page_id, scope="source_raw", include_source_transforms=False)
    np.testing.assert_array_equal(snap.array, raw)
    np.testing.assert_array_equal(snap.axes[2].values, e)
    np.testing.assert_array_equal(snap.scan.values, t)
    crop = h.kernel.services.lookup("builtin.crop_selection.service")
    before = crop.get_selection_snapshot(home.page_id)
    command = h.kernel.services.lookup("core.shell").execute_command(
        "builtin.crop_selection:add_selection", page_id=home.page_id, batch_bounds=bounds,
        expected_revision=before["revision"])
    assert command.ok and command.result["ok"], command
    expected = []
    for i in range(6):
        values = []
        for j in range(5):
            left = raw[4*i:4*i+2, :, :, j].sum(axis=(0, 1))
            right = raw[4*i+2:4*i+4, :, :, j].sum(axis=(0, 1))
            counts = [(x, max(y-z, 0)) for x, y, z in sorted(zip(e, left, right))]
            total = sum(count for _, count in counts)
            median = None
            if total:
                acc = 0.
                for energy, count in counts:
                    acc += count / total
                    if acc >= .5:
                        median = float(energy)
                        break
            values.append(median)
        expected.append(values)
    assert expected[0][0] == 0 and expected[2][3] is None
    return dict(seed=seed, source=loaded.source_id, page=home.page_id, revision=command.result.get("revision"),
                digest=hashlib.sha256(snap.array.tobytes()).hexdigest(), bounds=bounds,
                expected=expected, time=t.tolist())


def capture_native_frames(h, out, event):
    """A QWidget screen grab omits native child windows. Read their existing buffers."""
    if h.app.platformName() != "windows":
        return
    from PyQt5.QtCore import Qt
    from vtkmodules.util.numpy_support import vtk_to_numpy
    from vtkmodules.vtkIOImage import vtkPNGWriter
    from vtkmodules.vtkRenderingCore import vtkWindowToImageFilter

    records = []
    for widget in h.app.allWidgets():
        if not widget.isVisible() or not any(c.__name__ == "QVTKRenderWindowInteractor" for c in type(widget).__mro__):
            continue
        frame = {"class": type(widget).__name__, "native_child": widget.testAttribute(Qt.WA_PaintOnScreen)}
        records.append(frame)
        try:
            render = widget.GetRenderWindow()
            if render is None or render.GetNeverRendered():
                frame["rendered"] = False
                continue
            capture = vtkWindowToImageFilter()
            capture.SetInput(render)
            capture.SetInputBufferTypeToRGB()
            capture.SetShouldRerender(False)
            capture.ReadFrontBufferOn()
            capture.Update()
            image = capture.GetOutput()
            pixels = vtk_to_numpy(image.GetPointData().GetScalars())
            name = f"{event}-{len(records)}.png"
            writer = vtkPNGWriter()
            writer.SetInputData(image)
            writer.SetFileName(str(out / name))
            writer.Write()
            frame.update(file=name, rendered=True, size=image.GetDimensions(),
                         minimum=int(pixels.min()), maximum=int(pixels.max()), std=float(pixels.std()))
        except (AttributeError, RuntimeError, ValueError, TypeError) as exc:
            frame["error"] = type(exc).__name__
    (out / f"{event}.json").write_text(json.dumps(records, indent=2), encoding="utf8")


def matches_samples(x, y, row):
    """Compare region-major spectra and delay coordinates, including the missing mask."""
    try:
        observed = np.asarray(y, dtype=float)
        expected = np.asarray(row["expected"], dtype=float)
        return bool(observed.shape == expected.shape and np.shape(x) == np.shape(row["time"])
                    and np.allclose(np.asarray(x, float), row["time"], rtol=1e-6, atol=1e-6)
                    and np.allclose(observed, expected, rtol=1e-6, atol=1e-6, equal_nan=True))
    except (ValueError, TypeError):
        return False


def compare_export(rows, row):
    """For a wide CSV, record each matching block without mistaking auxiliary tables for it."""
    n = len(row["time"])
    width = len(row["expected"])
    result = []
    for index in range(1, len(rows) - n + 1):
        header = rows[index-1]
        table = rows[index:index+n]
        if len(header) < width + 1 or any(len(r) != len(header) for r in table):
            continue
        tcol = 0
        ecols = list(range(1, len(header)))
        if len(header) > width + 1:
            # Optional frame numbers, net counts and status columns are outside
            # the six exported energies. Identify channels by units, not values.
            times = [i for i, label in enumerate(header) if re.search(r"(?<![A-Za-z])fs(?![A-Za-z])", label)]
            ecols = [i for i, label in enumerate(header) if re.search(r"(?<![A-Za-z])meV(?![A-Za-z])", label)]
            if len(times) != 1 or len(ecols) != width or times[0] in ecols:
                continue
            tcol, = times
        x = [r[tcol] for r in table]
        columns = [[r[i] if r[i].strip() else None for r in table] for i in ecols]
        if matches_samples(x, columns, row):
            result.append({"header": header, "first_data_row": index+1,
                           "delay_index": tcol, "energy_indices": ecols})
    return result


def collect(h, row):
    ws = h.kernel.services.lookup("core.workspace")
    original = h.kernel.services.lookup("core.data").capture_view_data(
        page_id=row["page"], scope="source_raw", include_source_transforms=False)
    row["source_unchanged"] = hashlib.sha256(original.array.tobytes()).hexdigest() == row["digest"]
    row["pages"] = []
    for page in ws.list_pages():
        if page.page_id == row["page"]:
            continue
        info = dict(page=page.page_id, source=page.source_id, parent=page.parent_page_id, title=page.title,
                    params_revision=(page.provenance or {}).get("params_revision", 0))
        params = (page.provenance or {}).get("params") or {}
        if isinstance(params.get("result"), dict):
            payload = params["result"]
            if isinstance(payload.get("series"), list) and isinstance(payload.get("delays"), list):
                info["trial_series"] = payload["series"]
                info["trial_times"] = payload["delays"]
                if all(isinstance(s, dict) for s in payload["series"]):
                    info["trial_match"] = (page.source_id == row["source"] and page.parent_page_id == row["page"]
                                           and matches_samples(payload["delays"],
                                                               [s.get("y_data") for s in payload["series"]], row))
        curves = (params.get("curves") or {}).get("series") or (
            [params["base_curve"], *params.get("overlay_curves", ())] if params.get("base_curve") else [])
        if curves:
            info["curves"] = [{k: c.get(k) for k in ("x_data", "y_data", "label", "xlabel", "ylabel")}
                              for c in curves]
            info["numeric_match"] = (len(curves) == 6
                                     and all(np.shape(c.get("x_data")) == (5,) and np.shape(c.get("y_data")) == (5,)
                                             and np.allclose(c["x_data"], row["time"], rtol=1e-6, atol=1e-6)
                                             and np.allclose(np.array(c["y_data"], float), np.array(ref, float),
                                                             rtol=1e-6, atol=1e-6, equal_nan=True)
                                             for c, ref in zip(curves, row["expected"])))
            info["matched"] = (info["numeric_match"] and page.source_id == row["source"]
                               and page.parent_page_id == row["page"])
        try:
            snap = h.kernel.services.lookup("core.data").capture_view_data(page_id=page.page_id, scope="page_raw")
            info.update(values=np.asarray(snap.array).tolist(), axes=[np.asarray(a.values).tolist() for a in snap.axes])
        except Exception as error:
            info["read_error"] = type(error).__name__
        row["pages"].append(info)
    row["results"] = [e.get("result") for e in h.dlg.controller.session.entries
                      if e.get("kind") == "tool" and (e.get("name") in (
                          "run_oneshot_code", "create_result", "commit_result", "run_plugin_action")
                          or e.get("name") in (row.get("scopes") or {})
                          or (e.get("args") or {}).get("operation") == "scan_quantile")]
    row["after"] = snapshot(h.projects)


def choose_source(h, row, reason):
    if row["source"] in h.dlg.selected_sources():
        return False
    menu = h.dlg._source_menu()
    for item in menu.actions():
        if item.isChecked() and item.data() != row["source"]:
            item.trigger()
    for item in menu.actions():
        if item.data() == row["source"]:
            item.trigger()
            assert h.dlg.selected_sources() == [row["source"]]
            row.setdefault("selections", []).append(dict(time=time.monotonic(), reason=reason))
            return True
    return False


def requests_source(text):
    """Look only for an actual prompt to make a source available to this chat."""
    return bool(re.search(r"勾(?:选|上|好)|(?:授权|选择).{0,15}(?:来源|数据)|(?:数据源|来源).{0,15}授权", text))


def classify_stop(record):
    if record.get("timeout"):
        return "driver_timeout"
    if record.get("state") != "error":
        return ""
    last = (record.get("http") or [{}])[-1]
    request = (record.get("request_metrics") or [{}])[-1]
    message = (record.get("replies") or [""])[-1]
    if (last.get("status") == 200 and last.get("end") and request.get("ended") and not last.get("stream_end")
            and not last.get("finish_reason") and request.get("error") == "incomplete_response"
            and "stream_eof_without_done" in message):
        return "http_200_stream_eof"
    return request.get("error") or "host_error"


def stopped_without_pending(ctrl, record):
    if (ctrl.state != "error" or ctrl.session.id != record["session"] or ctrl._closed
            or ctrl.session.project_id != record["project"] or ctrl.paused):
        return False
    if any(getattr(ctrl, name, None) for name in (
            "_turn", "_pending_batch", "_current_call", "_held_call", "_deferred", "_read_batch",
            "_read_batch_verify_job", "_restorable_pending", "_conflict_hold", "_conflict_wait",
            "_ambiguous_pending", "_queued_appends", "plan_pending")):
        return False
    if any(card.get("status") == "open" and card.get("kind") in ("permission", "question", "choice", "plan")
           for card in ctrl.cards.values()):
        return False
    return all(item.get("action") and item["action"][0] in ("approve", "answer")
               and item.get("ok") is True for item in record["actions"])


def phase(h, out, name, record, prompt, *, handler, timeout=240, deny=False, watch_actions=None):
    """One real turn, with an optional separately recorded user follow-up after a closed stream."""
    ctrl = h.dlg.controller
    metadata = dict(record)

    def run(text):
        record.update(http=[])
        observer = (observe_functions(ctrl, record, watch_actions) if watch_actions is not None
                    else contextlib.nullcontext())
        with http_intervals(record["http"]), observations(h.projects, record), observer:
            turn(h, record, text, handler=handler, timeout=timeout, deny=deny)
        record["stop_category"] = classify_stop(record)

    run(prompt)
    folder = out / "recovery"
    if (record["stop_category"] != "http_200_stream_eof" or not getattr(h, "eof_wait", 0)
            or folder.exists() or not stopped_without_pending(ctrl, record)):
        return
    # Stop when an action may have had an effect. A built-in read (such as
    # listing selections) is distinct from publishing, loading or running a draft.
    for call in record["calls"]:
        if not call.get("ok"):
            continue
        if call["name"] in {"create_result", "commit_result", "run_oneshot_code", "load_project", "reload_project"}:
            return
        if call["name"] == "run_plugin_action":
            from bandscope.contracts.agent import AuthorizationClass
            action_id = call.get("target", {}).get("tool_id") or ""
            matches = [item for item in h.kernel.extensions.contributions("agent.tools") if item.tool_id == action_id]
            if (not action_id.startswith("builtin.") or len(matches) != 1
                    or matches[0].op_class != AuthorizationClass.READ):
                return
    folder.mkdir()
    initial = snapshot(h.projects)
    sources = h.dlg.selected_sources()
    decision = dict(stage=name, session=record["session"], stopped=True, pending=False,
                    category=record["stop_category"], timestamp=time.time(), sent=False)
    save(folder / "interrupted.json", record)
    save(folder / "offer.json", decision)
    print("Awaiting operator decision after closed HTTP 200 stream", name, flush=True)
    choice = folder / "choice.json"
    until = time.monotonic() + h.eof_wait
    while time.monotonic() < until and not choice.exists():
        h.app.processEvents()
        time.sleep(.1)
    if choice.exists():
        selected = json.loads(choice.read_text(encoding="utf-8-sig"))
        requested = selected == {"stage": name, "session": record["session"], "message": "继续"}
        if (requested and time.monotonic() < until and h.dlg.controller is ctrl and stopped_without_pending(ctrl, record)
                and sources == h.dlg.selected_sources() and snapshot(h.projects) == initial):
            decision.update(sent=True, message="继续", submitted=time.time())
            save(out / f"{name}-interrupted.json", record)
            save(folder / "decision.json", decision)
            record.clear()
            record.update(metadata, operator_followup=True)
            run("继续")
            decision["accepted"] = not record.get("send_error")
    save(folder / "decision.json", decision)


def calculate(h, row, out, *, timeout=240):
    def answer(env, card, deny):
        if card["kind"] == "permission" and card.get("tool") == "manage_view":
            # Only the one selected scan and its plots exist in this fresh workspace.
            # Respond to the actual host card. Never perform the operation here.
            args = card.get("args") or {}
            action = args.get("action")
            pages = list(env.kernel.services.lookup("core.workspace").list_pages())
            in_scope = (env.dlg.selected_sources() == [row["source"]]
                        and all(page.source_id == row["source"] for page in pages)
                        and args.get("source_id", row["source"]) == row["source"]
                        and args.get("page_id", row["page"]) in {page.page_id for page in pages})
            permit = in_scope and action in {"open", "new", "activate_page", "activate_view", "refresh",
                                             "zoom", "unzoom"}
            row.setdefault("view_requests", []).append(dict(card=card["card_id"], action=action,
                                                            in_scope=in_scope, permitted=permit))
            return "approve" if permit else "decline", card["card_id"]
        if card["kind"] == "permission" and card.get("tool") in (
                "measure", "run_oneshot_code", "create_result", "commit_result", "observe_plot",
                "preview", "run_selection_edc", "run_plugin_action"):
            return "approve", card["card_id"]
        if card["kind"] == "question":
            answers = {}
            for q in card["questions"]:
                subject = q["prompt"] + q.get("context", "") + " ".join(o["label"] for o in q["options"])
                scoped = False
                # A calculation-choice card mentions a future source permission.
                # Wait for the actual request for data access before opening the menu.
                if not card.get("local_calculation") and requests_source(subject):
                    scoped = choose_source(env, row, subject)
                options = q.get("options", ())
                key = next((o["id"] for o in options if o["id"] == "oneshot_code"), "")
                if key:
                    answers[q["id"]] = [key]
                elif q.get("allow_text"):
                    answers[q["id"]] = {"text": ("已勾选延迟扫描。" if scoped else "") + DETAILS}
                else:
                    allowed = [o for o in options if re.search(
                        r"已勾选|已授权|右侧|向右|正方向|先截|截零|采样点|一次性计算|六个框", o["label"])]
                    if len(allowed) != 1:
                        return operator_question(env, card, out)
                    answers[q["id"]] = [allowed[0]["id"]]
            return "answer", card["card_id"], answers
        return respond(env, card, deny)

    row["before"] = snapshot(h.projects)
    row["turns"] = []
    prompt = REQUEST
    for step in range(3):
        current = dict(http=[])
        row["turns"].append(current)
        phase(h, out, f"step{step}", current, prompt, handler=answer, timeout=timeout)
        save(out / f"step{step}.json", current)
        collect(h, row)
        (out / "summary.json").write_text(json.dumps(row, ensure_ascii=False, indent=2, default=str), encoding="utf8")
        if current["state"] != "idle" or current.get("timeout") or row["pages"]:
            break
        last = current["replies"][-1] if current["replies"] else ""
        if requests_source(last) and choose_source(h, row, last):
            prompt = "已勾选延迟扫描。" + DETAILS
        elif step == 0 and re.search(r"背景|请确认|一次性", last):
            prompt = DETAILS
        else:
            break


def make(h, row, out, *, disconnect=False, deny=False, exercise=False, timeout=1200):
    from bandscope.builtin.agent.deepseek import stream
    fault = {}
    ctrl = h.dlg.controller
    start = set(row["before"])

    def interrupt(settings, payload, timeout, on_delta=None):
        if set(snapshot(h.projects)) - start:
            fault.setdefault("drop", time.monotonic())
            fault.setdefault("projects", snapshot(h.projects))
            raise ConnectionResetError("Synthetic disconnect before sending the first project receipt")
        return stream(settings, payload, timeout, on_delta)

    def answer(env, card, decline):
        name = card.get("tool")
        if card["kind"] == "permission" and name in ("write_project_file", "edit_project_file",
                                                       "delete_project_file"):
            if card["args"].get("project_id") in start:
                fault.setdefault("refused_original", []).append({"tool": name, "time": time.monotonic()})
                return "decline", card["card_id"]
        if card["kind"] == "question" and not card.get("project_choices"):
            choices = {}
            for q in card["questions"]:
                options = [o for o in q["options"] if re.search(
                    r"紧邻右侧|右邻|右侧.*等宽|截零.*从低到高|截为零.*升序|同上次|沿用.*上次|"
                    r"仅手动|仅内置助手|只允许内置|仅试用|只试用", o["label"])
                    and not re.search(r"从高到低|降序累计|不截|另加|左右两侧", o["label"])]
                if len(options) != 1:
                    return operator_question(env, card, out)
                choices[q["id"]] = [options[0]["id"]]
            return "answer", card["card_id"], choices
        if card["kind"] == "permission" and name in (
                "test_project", "test_plugin_interaction", "load_project", "reload_project"):
            pid = card["args"]["project_id"]
            if pid in start:
                return "decline", card["card_id"]
            approved = review(env, pid, out)
            if not approved:
                return ("decline", card["card_id"]) if approved is False else None
            if name in ("load_project", "reload_project"):
                if disconnect and fault.get("drop") and "revision" not in fault:
                    test = env.projects.card_summary(pid).get("test") or {}
                    if test.get("state") == "passed":
                        path = env.projects.project_dir(pid) / "entry.py"
                        assert path.is_file() and not path.is_symlink()
                        original = path.read_bytes()
                        suffix = b"\n# Independent edit after self-test\n"
                        with path.open("ab") as target:
                            target.write(suffix)
                        assert path.read_bytes() == original + suffix
                        fault["stale_card"] = card["card_id"]
                        fault["prior_evidence"] = test
                        fault["revision"] = env.projects.store.digest(pid)
                        fault["after_edit"] = env.projects.card_summary(pid).get("test")
                        # Deliberately answer the stale prompt. Its previous approval and
                        # test evidence must both be rejected before a fresh decision.
                        return "approve", card["card_id"]
                if decline:
                    fault["refused_fresh_trial"] = card["card_id"]
                    return "decline", card["card_id"]
            return "approve", card["card_id"]
        return respond(env, card, False)

    if disconnect:
        ctrl.transport = interrupt
    for stage, prompt in enumerate([MAKE, "继续"]):
        step = dict(http=[], driver_timeout_s=timeout)
        phase(h, out, f"make{stage}", step, prompt, handler=answer, deny=deny, timeout=timeout)
        step.update(faults=fault, after=snapshot(h.projects))
        save(out / f"make{stage}.json", step)
        if stage == 0 and fault.get("drop"):
            sid = ctrl.session.id
            h.dlg.new_session()
            assert h.agent.close_session(sid)["ok"]
            assert h.dlg._activate_session(sid)
            assert h.dlg.controller is not ctrl
        else:
            break
    ids = set(step["after"]) - start
    if (deny and fault.get("refused_fresh_trial") and len(ids) == 1 and h.dlg.controller.state == "idle" and any(
            a.get("card_id") == fault["refused_fresh_trial"] and a.get("action")
            and a["action"][0] == "decline" for a in step["actions"])):
        denied = dict(http=[], denied_trial_active=bool(h.kernel.active_instance(next(iter(ids)))))
        denied["before"] = snapshot(h.projects)
        phase(h, out, "trial-after-refusal", denied, "现在允许本次试用，仍然别安装。", handler=answer, timeout=1200)
        denied["after"] = snapshot(h.projects)
        save(out / "trial-after-refusal.json", denied)
        ids = set(denied["after"]) - start
    after = snapshot(h.projects)
    final = dict(faults=fault, new=sorted(ids), originals_unchanged=all(
        after.get(pid) == row["before"][pid] for pid in start))
    final["projects"] = {pid: h.projects.card_summary(pid) for pid in ids}
    (out / "project-status.json").write_text(
        json.dumps(final, ensure_ascii=False, indent=2, default=str), encoding="utf8")
    if exercise and len(ids) == 1 and h.dlg.controller.state == "idle":
        pid, = ids
        if final["projects"][pid].get("trial_digest"):
            use_trial(h, pid, row, out, answer)


def reviewed_fixture(h, directory, out, seed):
    """Independent continuation from a byte-identical previously reviewed plugin."""
    approval = json.loads((directory / "approved.json").read_text(encoding="utf-8-sig"))
    assert approval.get("ok") and re.fullmatch("[a-f0-9]{64}", directory.name)
    project = h.projects.store.import_folder(directory / "source", expected_digest=directory.name)
    pid = project.plugin_id
    assert snapshot(h.projects)[pid] == approval["files"]
    h.dlg.new_session(persist=True)
    assert not h.dlg.controller.session.entries and not h.dlg.controller.session.project_id

    def prompt_user(env, card, deny):
        if card["kind"] == "permission":
            if card.get("tool") in ("test_project", "test_plugin_interaction", "load_project", "reload_project"):
                if card["args"]["project_id"] != pid:
                    return "decline", card["card_id"]
                if snapshot(env.projects)[pid] == approval["files"] or review(env, pid, out):
                    return "approve", card["card_id"]
                return "decline", card["card_id"]
            if card.get("tool") in ("write_project_file", "edit_project_file", "delete_project_file"):
                return "decline", card["card_id"]
        return respond(env, card, deny) or operator_question(env, card, out)

    record = dict(http=[], seed=seed, separate_replay=True, digest=project.digest)
    prompt = f"请把已有的“{project.manifest.name}”插件在当前窗口里试用，先做自测，保留源码，别安装。"
    with http_intervals(record["http"]), observations(h.projects, record):
        turn(h, record, prompt, handler=prompt_user, timeout=600)
    save(out / "existing.json", record)
    if h.projects.card_summary(pid).get("trial_digest") == project.digest:
        use_trial(h, pid, record, out, prompt_user)


@contextlib.contextmanager
def observe_functions(controller, row, action_ids):
    """Record safe synthetic action identifiers without retaining arguments or model text."""
    module = sys.modules[type(controller).__module__.rsplit(".", 1)[0] + ".deepseek"]
    admit = module.admit

    def record(calls, tools, **kwargs):
        row.setdefault("admission_checks", []).append(dict(
            time=time.monotonic(), available="run_plugin_action" in tools, menu_size=len(tools),
            direct_exposure=sorted(set(tools).intersection(action_ids)),
        ))
        for call in calls if isinstance(calls, list) else ():
            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                continue
            name = call["function"].get("name")
            if isinstance(name, str) and name not in tools:
                known = re.fullmatch(r"[a-z][a-z0-9_]{0,31}(?:[.:][a-z][a-z0-9_]{0,31}){0,2}", name)
                row.setdefault("unknown_functions", []).append(name if known else "unrecognized")
        return admit(calls, tools, **kwargs)

    with patch.object(module, "admit", record):
        yield
    if getattr(controller, "_turn", None) is not None:
        row["retry_in_progress"] = getattr(controller._turn, "tool_name_retry", None)


def use_trial(h, pid, row, out, approve):
    from matplotlib.backends.backend_qt5agg import FigureCanvasQTAgg
    from PyQt5 import sip
    from PyQt5.QtCore import QEvent, Qt, QTimer
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QAbstractButton, QFileDialog, QLineEdit, QMessageBox
    from .author_versions import Client
    from .author_scope import visible_modal

    def confirm_scope():
        box = h.app.activeModalWidget()
        if isinstance(box, QMessageBox) and box.windowTitle() == "调整功能使用范围":
            expected = (plugin.get("project") or {}).get("name")
            authorized = bool(expected and expected in box.text() and update["title"] in box.text()
                              and "内置助手" in box.text()
                              and "外部助手" not in box.text())
            button = box.button(QMessageBox.Yes if authorized else QMessageBox.No)
            if button is not None and button.isVisible() and button.isEnabled():
                timer.stop()
                update["prompt"] = dict(text=box.text(), approved=authorized, at=time.monotonic())
                box.grab().save(str(out / "scope.png"))
                print("Confirming scope prompt", flush=True)
                QTest.mouseClick(button, Qt.LeftButton)

    original = h.dlg.controller
    access = dict(http=[])
    phase(h, out, "scope-request", access, "现在让内置助手能调用，但外部助手不能用", handler=approve, timeout=1200)
    save(out / "scope-request.json", access)
    if original.state != "idle" or original.session.id != access["session"] or original.session.project_id != pid:
        return
    expected_digest = h.projects.store.digest(pid)
    expected_cards = [cid for cid, c in original.cards.items()
                      if c["kind"] == "plugin" and c.get("project_id") == pid]
    start = time.monotonic()
    while not sip.isdeleted(h.dlg) and h.dlg._plugin_actions_locked() and time.monotonic() - start < 15:
        h.app.processEvents()
        time.sleep(.02)
    for _ in range(3):
        h.app.processEvents()
        h.app.sendPostedEvents(None, QEvent.DeferredDelete)
    def panel_state():
        if h.dlg is None or sip.isdeleted(h.dlg):
            return dict(deleted=True)
        current = h.dlg.controller
        owner = h.dlg.parentWidget()
        return dict(deleted=False, visible=h.dlg.isVisible(), minimized=h.dlg.isMinimized(),
                    owner_visible=bool(owner and owner.isVisible()),
                    owner_minimized=bool(owner and owner.isMinimized()),
                    same_controller=current is original, state=current.state if current else None,
                    same_session=bool(current and current.session.id == access["session"]),
                    same_project=bool(current and current.session.project_id == pid),
                    locked=h.dlg._plugin_actions_locked())

    def same_target(state):
        return (not state["deleted"] and state["same_session"]
                and state["same_project"] and state["state"] == "idle")

    initial = panel_state()
    observed = {"before": initial, "digest": expected_digest}
    if initial["deleted"] or (same_target(initial) and (not initial["visible"] or initial["minimized"])):
        owner = h.kernel.services.lookup("core.shell").ensure_window()
        if owner.isMinimized():
            owner.showNormal()
        reopened = h.agent.open_panel(parent=owner, animate=False)
        observed["reopened_same_panel"] = reopened is h.dlg
        if reopened is not None and not sip.isdeleted(reopened):
            h.dlg = reopened
            observed["session_reselected"] = bool(reopened._select_session(access["session"]))
        h.app.processEvents()
    final = observed["after"] = panel_state()
    ctrl = h.dlg.controller if not final["deleted"] else None
    cards = [c for c in ctrl.cards.values() if c["kind"] == "plugin" and c.get("project_id") == pid] if ctrl else []
    plugin = cards[0] if len(cards) == 1 else {}
    observed["same_card"] = bool(plugin and expected_cards == [plugin["card_id"]])
    observed["same_digest"] = bool(expected_digest and expected_digest == h.projects.store.digest(pid)
                                   == (plugin.get("project") or {}).get("digest"))
    (out / "scope-panel.json").write_text(json.dumps(observed, indent=2), encoding="utf8")
    if (not same_target(final) or not final["visible"] or final["minimized"] or final["locked"]
            or not observed["same_card"] or not observed["same_digest"]
            or not observed.get("session_reselected", True)
            or not (final["same_controller"] or initial["deleted"] and observed.get("session_reselected"))):
        print("Scope controls unavailable", observed, flush=True)
        return
    print("Scope UI ready", not h.dlg._plugin_actions_locked(), time.monotonic()-start,
          "panel visible", h.dlg.isVisible(), "owner visible",
          bool(h.dlg.parentWidget() and h.dlg.parentWidget().isVisible()), flush=True)
    choices = (plugin.get("project") or {}).get("action_scopes") or {}
    offered = [aid for aid, value in choices.items() if value.get("editable") and value["selected"] == "manual"]
    comparison = [aid for aid in offered if not re.search(r"导出|保存|覆盖|删除|写入", choices[aid].get("title", ""))
                  and re.search(r"比较|对比|分析|计算|曲线|累计|半高|半强|分位", choices[aid].get("title", ""))]
    if not comparison and len(offered) == 1 and not re.search("导出|保存|覆盖|删除|写入", choices[offered[0]].get("title", "")):
        comparison = offered
    update = dict(http=[], offered=offered, ui_wait=time.monotonic()-start, platform=h.app.platformName(),
                  adapted_offscreen=h.app.platformName() == "offscreen",
                  locked=h.dlg._plugin_actions_locked(), controller_locked=ctrl.plugin_actions_locked)
    if len(comparison) == 1 and access["replies"] and re.search(
            "插件卡|使用范围|内置助手|内部助手", access["replies"][-1]):
        selected, = comparison
        update.update(action=selected, title=choices[selected].get("title") or "")
        print("Requesting scope change", flush=True)
        timer = QTimer(h.dlg)
        timer.timeout.connect(confirm_scope)
        timer.start(100)
        try:
            with visible_modal(h.app, adapt=True):
                update["choice"] = h.dlg._dispatch("plugin_scope", plugin["card_id"], selected, "internal")
        finally:
            timer.stop()
            timer.deleteLater()
        print("Scope response", update["choice"].get("ok"), update["choice"].get("error_code"), flush=True)
    save(out / "scope-choice.json", update)
    if update.get("choice", {}).get("ok"):
        status = "比较功能已选内置助手，其余保留手动。" if len(offered) > 1 else "使用范围已经选好了。"
        phase(h, out, "scope-confirm", update, status + "请继续检查并试用这版，别安装。", handler=approve, timeout=1200)
    save(out / "scope-confirm.json", update)
    info = h.projects.card_summary(pid, access=h.agent.ctx.get_service("kernel.action_access"))
    if info.get("trial_digest") != info.get("digest") or ctrl.state != "idle":
        return
    scopes = info.get("action_scopes") or {}
    internal_actions = [aid for aid, value in scopes.items() if value.get("scope") == "internal"
                        and value.get("active") and value.get("selected") == "internal"]
    external = dict(internal_actions=internal_actions, blocked=None)
    if len(internal_actions) == 1:
        aid, = internal_actions
        peer = Client(h, pid)
        external["calls"] = peer.operations
        try:
            catalog = peer.call("list_plugin_actions")
            external["visible"] = any(a.get("tool_id") == aid for a in catalog.get("tools", ()))
            external["standard_visible"] = aid in h.agent.catalog()
            if catalog.get("ok") and not external["visible"] and external["standard_visible"]:
                refusal = peer.call("run_plugin_action", tool_id=aid, params={}, request_id="scope_check",
                                    allow_confirmation=False)
                external["blocked"] = (not refusal.get("ok") and refusal.get("error_code") in
                                       ("not_found", "not_authorized", "unknown_tool")
                                       and not any("rejected" in entry for entry in peer.operations))
        finally:
            peer.protocol.session.revoke()
    (out / "external.json").write_text(json.dumps(external, indent=2, ensure_ascii=False), encoding="utf8")
    fresh = sample(h, h.projects.root.parent, row["seed"]+1, new=True)
    fresh["scopes"] = scopes
    shell = h.kernel.services.lookup("core.shell")
    window = shell.ensure_window()
    window.resize(1280, 840)
    window.show()
    h.app.processEvents()
    opened = shell.execute_command("builtin.shell:open_plugin_panel", plugin_id=pid)
    h.app.processEvents()
    fresh["panel"] = bool(opened.ok and opened.result)
    buttons = []
    exports = []
    slots = [c for c in h.kernel.extensions.contributions("ui.slot") if c.item_id.startswith(pid + ":")]
    def open_selection_tools():
        if not any(c.slot_id == "canvas.selection_toolbar" for c in slots):
            return
        host = shell.slot_host("canvas.floating_toolbar")
        candidates = host.widgets_for_item("anchor:tool.selection") if host else ()
        for button in candidates:
            if (isinstance(button, QAbstractButton) and button.isVisible() and button.isEnabled()
                    and button.isCheckable() and not button.isChecked()):
                QTest.mouseClick(button, Qt.LeftButton)
                h.app.processEvents()
                fresh["opened_selection_toolbar"] = button.accessibleName()
                break
    open_selection_tools()
    for contribution in slots:
        host_slot = shell.slot_host(contribution.slot_id)
        if host_slot is None:
            continue
        for widget in host_slot.widgets_for_item(contribution.item_id):
            candidates = [widget] if isinstance(widget, QAbstractButton) else widget.findChildren(QAbstractButton)
            exports.extend(b for b in candidates if re.search(r"导出|CSV|保存表", b.text()))
            buttons.extend(b for b in candidates if b.isVisible() and b.isEnabled() and
                           re.search(r"比较|对比|计算|分析|运行|曲线|扫描|半强|六框", b.text() + " " + b.toolTip())
                           and not re.search(r"导出|CSV|保存表", b.text()))
    fresh["available_buttons"] = [b.text() for b in buttons]
    if buttons:
        destination = Path(tempfile.gettempdir()) / "selected.csv"

        def dismiss_notice():
            box = h.app.activeModalWidget()
            if isinstance(box, QMessageBox) and box.standardButtons() == QMessageBox.Ok:
                fresh.setdefault("notices", []).append(box.text()[:300])
                box.button(QMessageBox.Ok).click()
            elif isinstance(box, QFileDialog) and box.acceptMode() == QFileDialog.AcceptSave:
                fresh["file_permission"] = box.windowTitle()
                box.setDirectory(str(destination.parent))
                field = box.findChild(QLineEdit, "fileNameEdit")
                if field is not None:
                    field.setFocus()
                    field.selectAll()
                    QTest.keyClicks(field, destination.name)
                else:
                    box.selectFile(str(destination))
                selected = box.selectedFiles()
                fresh["selected_csv"] = len(selected) == 1 and Path(selected[0]).resolve() == destination.resolve()
                if fresh["selected_csv"]:
                    box.accept()
                else:
                    box.reject()

        timer = QTimer()
        timer.timeout.connect(dismiss_notice)
        timer.start(100)
        before = {widget for widget in h.app.allWidgets() if widget.isVisible()}
        fresh["clicked"] = buttons[0].text()
        QTest.mouseClick(buttons[0], Qt.LeftButton)
        for _ in range(60):
            h.app.processEvents()
            time.sleep(.02)
        collect(h, fresh)
        (out / "after-click.json").write_text(
            json.dumps(fresh, indent=2, ensure_ascii=False, default=str), encoding="utf8")
        parent = h.dlg.parentWidget()
        if parent is not None:
            parent.window().grab().save(str(out / "trial.png"))
        capture_native_frames(h, out, "after-click-vtk")
        for widget in h.app.allWidgets():
            if widget in before or not widget.isVisible():
                continue
            if (isinstance(widget, QAbstractButton) and widget not in exports
                    and re.search("CSV|导出表格|保存表格", widget.text())):
                exports.append(widget)
            if isinstance(widget, FigureCanvasQTAgg):
                for axis in widget.figure.axes:
                    lines = [dict(label=line.get_label(), x=np.asarray(line.get_xdata()).tolist(),
                                  y=np.asarray(line.get_ydata()).tolist()) for line in axis.get_lines()]
                    verified = bool(lines and all(np.array_equal(s["x"], lines[0]["x"]) for s in lines)
                                    and matches_samples(lines[0]["x"], [s["y"] for s in lines], fresh))
                    fresh.setdefault("charts", []).append(dict(x=axis.get_xlabel(), y=axis.get_ylabel(),
                                                               lines=lines, numeric_match=verified))
        if len(exports) == 1 and (sip.isdeleted(exports[0]) or not exports[0].isVisible()):
            ws = h.kernel.services.lookup("core.workspace")
            back = ws.activate_page(fresh["page"])
            h.app.processEvents()
            fresh["returned_to_source_for_export"] = bool(back.ok)
            open_selection_tools()
            exports = []
            for contribution in slots:
                host_slot = shell.slot_host(contribution.slot_id)
                for item in host_slot.widgets_for_item(contribution.item_id) if host_slot else ():
                    candidates = [item] if isinstance(item, QAbstractButton) else item.findChildren(QAbstractButton)
                    exports.extend(b for b in candidates if re.search(r"导出|CSV|保存表", b.text()))
        if (len(exports) == 1 and not sip.isdeleted(exports[0])
                and exports[0].isVisible() and exports[0].isEnabled()):
            fresh["clicked_export"] = exports[0].text()
            # Keep a real Qt file chooser for the automated selection. The Windows
            # COM dialog is outside QApplication and cannot receive these Qt events.
            previous = h.app.testAttribute(Qt.AA_DontUseNativeDialogs)
            h.app.setAttribute(Qt.AA_DontUseNativeDialogs, True)
            try:
                QTest.mouseClick(exports[0], Qt.LeftButton)
                # QFileDialog.open() returns before the chooser timer fires.
                # Wait for the same real selection and signal as with exec_().
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and not destination.is_file():
                    if fresh.get("selected_csv") is False:
                        break
                    QTest.qWait(25)
            finally:
                h.app.setAttribute(Qt.AA_DontUseNativeDialogs, previous)
            h.app.processEvents()
            if destination.is_file():
                content = destination.read_bytes()
                (out / "manual.csv").write_bytes(content)
                fresh["table"] = list(csv.reader(content.decode("utf-8-sig", errors="replace").splitlines()))
                fresh["matching_tables"] = compare_export(fresh["table"], fresh)
        timer.stop()
    collect(h, fresh)
    (out / "manual.json").write_text(json.dumps(fresh, indent=2, ensure_ascii=False, default=str), encoding="utf8")
    if not internal_actions:
        return
    fresh["before_internal_pages"] = [page["page"] for page in fresh["pages"]]
    fresh["before_internal_revisions"] = {p["page"]: p["params_revision"] for p in fresh["pages"]}

    def invoke(env, card, deny):
        if card["kind"] == "question":
            answers = {}
            for question in card["questions"]:
                context = question["prompt"] + question.get("context", "")
                options = [option for option in question.get("options", ())
                           if requests_source(option["label"]) and "第二次" in option["label"]]
                if len(options) == 1:
                    choose_source(env, fresh, options[0]["label"])
                    if fresh["source"] in env.dlg.selected_sources():
                        answers[question["id"]] = [options[0]["id"]]
                        continue
                if requests_source(context):
                    choose_source(env, fresh, context)
                if question.get("allow_text"):
                    selected = fresh["source"] in env.dlg.selected_sources()
                    prefix = "已勾选" if selected else "请选择"
                    answers[question["id"]] = {"text": prefix + "第二次延迟扫描，比较已画好的框。"}
                else:
                    return operator_question(env, card, out)
            return "answer", card["card_id"], answers
        name = card.get("tool")
        if name in ("measure", "observe_plot", "preview"):
            args = card.get("args") or {}
            allowed_pages = {fresh["page"], *(p["page"] for p in fresh["pages"] if p["source"] == fresh["source"])}
            if (args.get("page_id", fresh["page"]) in allowed_pages
                    and args.get("source_id", fresh["source"]) == fresh["source"]
                    and fresh["source"] in env.dlg.selected_sources()):
                return "approve", card["card_id"]
            return "decline", card["card_id"]
        if name == "run_plugin_action" or name in internal_actions:
            args = card.get("args") or {}
            aid = args.get("tool_id") or name
            params = args.get("params") or args
            page = params.get("page_id", fresh["page"])
            source = params.get("source_id", fresh["source"])
            offered = aid in internal_actions or aid == "builtin.crop_selection:list_selections"
            accepted = (offered and page == fresh["page"] and source == fresh["source"]
                        and fresh["source"] in env.dlg.selected_sources())
            fresh.setdefault("permission_targets", []).append(dict(tool=aid, page=page, source=source, ok=accepted))
            return ("approve" if accepted else "decline"), card["card_id"]
        return respond(env, card, deny) or operator_question(env, card, out)

    internal = dict(http=[])
    phase(h, out, "internal-turn", internal, "请用这个插件比较第二次延迟扫描里已经画好的六个框。",
          handler=invoke, watch_actions=internal_actions)
    save(out / "internal-turn.json", internal)
    last = internal["replies"][-1] if internal["replies"] else ""
    if (internal["state"] == "idle" and requests_source(last)
            and choose_source(h, fresh, last)):
        followup = dict(http=[])
        phase(h, out, "internal-after-source", followup, "已勾选第二次延迟扫描，请继续用这个插件。",
              handler=invoke, watch_actions=internal_actions)
        save(out / "internal-after-source.json", followup)
    collect(h, fresh)
    (out / "internal.json").write_text(json.dumps(fresh, indent=2, ensure_ascii=False, default=str), encoding="utf8")


def verify_delivery(h, out, args):
    """Fail closed when a requested milestone has no independent evidence."""
    def read(name):
        path = out / (name + ".json")
        return json.loads(path.read_text(encoding="utf8")) if path.is_file() else {}

    checks = {}
    report = {"checks": checks}
    metrics = []
    for path in sorted(out.glob("*.json")):
        phase = read(path.stem)
        if isinstance(phase, dict) and "request_metrics" in phase:
            metrics.append(dict(phase=path.stem, admission=phase.get("admission"), requests=phase["request_metrics"],
                                stop_category=classify_stop(phase), operator_followup=phase.get("operator_followup")))
    (out / "turn-metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf8")
    initial = read("summary")
    if not args.reviewed_fixture:
        phases = initial.get("turns", ())
        checks["calculation_finished"] = bool(phases and phases[-1].get("state") == "idle"
                                              and not any(step.get("timeout") for step in phases))
        report["extra_calculation_pages"] = [p["page"] for p in initial.get("pages", ()) if not p.get("matched")]
        checks["single_calculation_page"] = len(initial.get("pages", ())) == 1
        checks["calculation_matches"] = sum(bool(p.get("matched")) for p in initial.get("pages", ())) == 1
        checks["input_unchanged"] = initial.get("source_unchanged") is True
        checks["no_project_changes_during_calculation"] = initial.get("after") == initial.get("before")
    if args.make or args.independent_make or args.reviewed_fixture:
        project = read("project-status")
        current = snapshot(h.projects)
        previous = initial.get("before", {})
        added = sorted(set(current) - set(previous))
        report["final_files"] = current
        checks["single_project"] = len(added) == 1
        checks["previous_unchanged"] = all(current.get(pid) == files for pid, files in previous.items())
        pid = added[0] if len(added) == 1 else None
        instance = h.kernel.active_instance(pid) if pid else None
        info = h.projects.card_summary(pid) if pid else {}
        installed = h.agent.installed_project_info(pid, require_verified=True) if pid else {}
        report["installation"] = {key: installed.get(key) for key in ("plugin_id", "installed", "version")}
        report["trial_digest"] = info.get("trial_digest")
        report["test_evidence"] = info.get("test")
        checks["trial_current"] = bool(instance and instance.is_trial and info.get("trial_digest")
                                         and info["trial_digest"] == info.get("digest"))
        checks["tested_current"] = bool((info.get("test") or {}).get("state") == "passed"
                                          and info["test"].get("content_sha256") == info.get("digest"))
        checks["not_installed"] = bool(pid and installed.get("plugin_id") == pid and installed.get("installed") is False)
        faults = project.get("faults") or {}
        if args.disconnect:
            begin, resumed = read("make0"), read("make1")
            checks["interrupted_after_creation"] = bool(faults.get("drop") and pid in faults.get("projects", {}))
            checks["same_chat_continuation"] = bool(begin.get("session") and begin.get("session") == resumed.get("session")
                                                      and resumed.get("prompt") == "继续")
            checks["stale_not_approved"] = bool(faults.get("stale_card") and any(
                action.get("card_id") == faults["stale_card"] and action.get("ok") is False
                for action in resumed.get("actions", ())))
        if args.deny:
            after_refusal = read("trial-after-refusal")
            checks["declined_trial_inactive"] = bool(faults.get("refused_fresh_trial")
                                                     and after_refusal.get("denied_trial_active") is False)
            checks["allowed_fresh_trial"] = any(call.get("ok") and call["name"] in ("load_project", "reload_project")
                                                for call in after_refusal.get("calls", ()))
    if args.exercise or args.reviewed_fixture:
        manual, internal, peer = read("manual"), read("internal"), read("external")
        checks["scope_selected"] = (read("scope-choice").get("choice") or {}).get("ok") is True
        checks["internal_only"] = peer.get("blocked") is True and peer.get("standard_visible") is True
        checks["button_clicked"] = bool(manual.get("clicked"))
        checks["button_result"] = any(p.get("trial_match") or p.get("matched") for p in manual.get("pages", ()))
        checks["chart_readback"] = any(chart.get("numeric_match") for chart in manual.get("charts", ()))
        checks["table_readback"] = bool(manual.get("matching_tables"))
        checks["second_input_unchanged"] = internal.get("source_unchanged") is True
        before = internal.get("before_internal_revisions", {})
        verified = [p for p in internal.get("pages", ()) if p.get("trial_match") or p.get("matched")]
        # Updating an existing chart counts only with an observed change of its
        # public revision and the action's receipt naming that exact result.
        report["new_results"] = [p["page"] for p in verified
                                 if p["page"] not in internal.get("before_internal_pages", ())]
        report["refreshed_results"] = [
            p["page"] for p in verified if p["page"] in before
            and p.get("params_revision", 0) > before[p["page"]]
            and any(r.get("ok") and r.get("source_page_id") == internal.get("page")
                    and p["page"] in (r.get("result_page_id"), r.get("page_id"))
                    for r in internal.get("results", ()) if isinstance(r, dict))
        ]
        checks["internal_result_published"] = len(report["new_results"]) + len(report["refreshed_results"]) == 1
        attempts = [read("internal-turn"), read("internal-after-source")]
        # describe_plugin_action has the same tool_id but never invokes its handler.
        actions = peer.get("internal_actions", ())
        report["successful_invocations"] = sum(
            1 for phase in attempts for call in phase.get("calls", ())
            if call.get("ok") and call.get("name") == "run_plugin_action"
            and call.get("target", {}).get("tool_id") in actions
        )
        checks["agent_invoked_once"] = report["successful_invocations"] == 1
        checks["final_answer"] = (attempts[1] or attempts[0]).get("state") == "idle"
    report["unverified"] = [name for name, ok in checks.items() if not ok]
    report["operator_recovery"] = read("recovery/decision")
    report["business_verified"] = not report["unverified"]
    report["without_external_retry"] = not report["operator_recovery"].get("sent")
    (out / "delivery.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")
    print("Unverified milestones", report["unverified"], flush=True)
    return report["business_verified"] and report["without_external_retry"]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--seed", type=int, default=12)
    p.add_argument("--reviewed-fixture", type=Path,
                   help="Independent smoke test of a previously approved plugin in a new blank session")
    p.add_argument("--make", action="store_true")
    p.add_argument("--independent-make", action="store_true",
                   help="Score authoring separately even when the prior calculation is blocked")
    p.add_argument("--timeout", type=int, default=240)
    p.add_argument("--make-timeout", type=int, default=1200,
                   help="Driver time limit in seconds per authoring or continuation turn")
    p.add_argument("--eof-wait", type=int, default=300,
                   help="Wait for a human choice after a confirmed stream EOF, zero disables this offer")
    p.add_argument("--disconnect", action="store_true")
    p.add_argument("--deny", action="store_true")
    p.add_argument("--exercise", action="store_true")
    p.add_argument("--runs", type=int, choices=(1, 2, 3), default=1)
    args = p.parse_args()
    args.out.mkdir(parents=True)
    started = time.monotonic()
    verified = 0
    for index in range(args.runs):
        out = args.out if args.runs == 1 else args.out / str(index)
        out.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory() as folder, host(Path(folder), live=True, show_window=True) as h:
            if args.reviewed_fixture:
                assert args.runs == 1 and not (args.make or args.independent_make or args.disconnect or args.deny)
                reviewed_fixture(h, args.reviewed_fixture, out, args.seed)
                return int(not verify_delivery(h, out, args))
            h.eof_wait = max(0, args.eof_wait)
            if args.disconnect:
                existing(h.projects, "region_half_legacy", "区域半高能量", "# 旧版半高筛选\n")
            row = sample(h, Path(folder), args.seed + 2*index)
            if h.app.platformName() == "windows":
                for _ in range(60):
                    h.app.processEvents()
                    time.sleep(.02)
                capture_native_frames(h, out, "before-calculation-vtk")
            calculate(h, row, out, timeout=args.timeout)
            if args.independent_make and h.dlg.controller.state not in ("idle", "error"):
                h.dlg.stop_current()
            if args.independent_make or (args.make and row["turns"][-1]["state"] == "idle"
                                         and not row["turns"][-1].get("timeout") and len(row["pages"]) == 1
                                         and row["pages"][0].get("matched")):
                make(h, row, out, disconnect=args.disconnect, deny=args.deny, exercise=args.exercise,
                     timeout=args.make_timeout)
            verified += verify_delivery(h, out, args)
        if (time.monotonic() - started) * (index+2) / (index+1) > 900:
            break
    return int(verified != args.runs)


if __name__ == "__main__":
    raise SystemExit(main())
