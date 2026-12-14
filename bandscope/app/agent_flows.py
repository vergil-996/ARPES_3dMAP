"""Host side of the personal library: discovery, drafts, validation and flow runs.

Every step of a flow goes through the session's own entry, so the grant, the page
version checks, the write de-duplication and the run record apply to it exactly as they
apply to a call that came from the model or from an MCP client. Algorithm steps have
no executor unless one is registered; generated code itself is never run here, only in the restricted process of agent_worker.
"""
from __future__ import annotations

import secrets
import threading
import time

import numpy as np

from bandscope.agent import grants
from bandscope.agent.flows import FlowError, bind_step, check_algorithm, check_flow, parameter_values
from bandscope.agent.personal import USABLE, LibraryError, parse_action
from bandscope.agent.tools import LIBRARY_TOOLS, Rejected, failure
from bandscope.app.agent_worker import VOLUME_KINDS, check_units, page_axes
from bandscope.app.plugin_results import register_outputs
from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target

#: Synthetic test runs one making task may start; a new grant starts a new budget.
TEST_BUDGET = 32
#: plugin_id -> callable(declaration, revision, params, target, window=None) -> validated outputs
RUNNERS = {}


def register_runner(plugin_id, runner):
    """Register the executor of one algorithm entry. None ships with the application."""
    RUNNERS[str(plugin_id)] = runner


def unregister_runner(plugin_id):
    RUNNERS.pop(str(plugin_id), None)


def library_of(session):
    return session.window.__dict__.get("_personal_library")


def _resolve(library, reference):
    parsed = parse_action(reference)
    if not parsed or library is None:
        return None
    entry = library.entry(parsed[0])
    revision = library.revision(parsed[0], parsed[1]) if parsed[1] is not None else library.default(parsed[0])
    if entry is None or revision is None or revision.state != USABLE:
        return None
    return {"plugin_id": parsed[0], "version": revision.version, "digest": revision.digest}


_ISOLATED = None


def isolated_runner():
    """The restricted-process runner, or None while isolation has not been verified here."""
    global _ISOLATED
    if _ISOLATED is None:
        from bandscope.app.agent_worker import IsolatedRunner, isolation_passed
        _ISOLATED = IsolatedRunner() if isolation_passed() else False
    return _ISOLATED or None


def close_isolated_runner():
    """Release the cached restricted-process runner and its staged runtime."""
    global _ISOLATED
    runner, _ISOLATED = _ISOLATED, None
    if runner:
        runner.close()


def _tested(revision) -> bool:
    """Generated code runs only after its own synthetic test passed in this environment."""
    test = revision.record.get("test") if revision is not None else None
    return isinstance(test, dict) and test.get("passed") is True


def resolve_action(library, reference):
    """The bound library action behind library:<id>@<version>, or None when it is not usable."""
    return _resolve(library, reference)


def library_call(session, name, args):
    """Dispatch of the library tools; both entry points reach the same functions."""
    library = library_of(session)
    try:
        if name == "list_plugin_actions":
            return dict(ok=True, actions=list(library.actions()) if library is not None else [])
        if library is None:
            return failure("library_unavailable", executed=False)
        if name == "describe_plugin_action":
            parsed = parse_action(args["action_id"])
            if not parsed:
                return failure("unknown_action", action_id=args["action_id"], executed=False)
            return dict(ok=True, action_id=args["action_id"], **library.describe(parsed[0], parsed[1]))
        if name == "save_draft":
            return _save_draft(library, args)
        if name == "validate_draft":
            return _validate_draft(library, args)
        if name == "test_algorithm":
            return _test_algorithm(session, library, args)
        if name == "run_volume_action":
            return _run_volume_action(session, library, args)
        return _run_action(session, library, args)
    except LibraryError as exc:
        return failure(exc.code, executed=False, **exc.details)
    except FlowError as exc:
        return failure("invalid_flow", field=exc.field, reason=exc.code, executed=False, **exc.details)


def _save_draft(library, args):
    kind = args["kind"]
    declaration = args["declaration"]
    if not isinstance(declaration, dict):
        return failure("invalid_declaration", executed=False)
    declaration = {**declaration, "kind": kind}
    revision = library.save_draft(
        args["plugin_id"], kind, declaration,
        name=str(args.get("name") or declaration.get("name") or ""),
        description=str(args.get("description") or declaration.get("description") or ""))
    problems = (_problems(library, kind, declaration))
    return dict(ok=True, plugin_id=args["plugin_id"], kind=kind, version=revision.version,
                digest=revision.digest, state=revision.state, problems=problems)


def _problems(library, kind, declaration):
    if kind == "flow":
        return check_flow(declaration, resolve=lambda reference: _resolve(library, reference))
    return check_algorithm(declaration)


def _validate_draft(library, args):
    plugin_id, version = args["plugin_id"], args["version"]
    entry = library.entry(plugin_id)
    if entry is None:
        raise LibraryError("entry_missing", plugin_id=plugin_id)
    problems = _problems(library, entry.kind, library.payload(plugin_id, version))
    if problems:
        return failure("invalid_declaration", plugin_id=plugin_id, version=version,
                       problems=problems[:8], executed=False)
    # A static check never replaces the last usable algorithm: only a passed synthetic
    # test publishes one. A flow has no generated code, so its check is the whole check.
    publish = entry.kind != "algorithm"
    revision = library.mark_usable(plugin_id, version, {"checked": "static", "problems": 0},
                                   publish=publish)
    default = library.default(plugin_id)
    return dict(ok=True, plugin_id=plugin_id, kind=entry.kind, version=revision.version,
                digest=revision.digest, state=revision.state,
                default_version=default.version if default is not None else None,
                next_action="" if publish else
                "用 test_algorithm 在合成样本上验证，通过后才会替换默认版本。")


def _run_action(session, library, args):
    action_id = args["action_id"]
    parsed = parse_action(action_id)
    if not parsed:
        return failure("unknown_action", action_id=action_id, executed=False)
    plugin_id, version = parsed
    entry = library.entry(plugin_id)
    if entry is None:
        return failure("action_unavailable", action_id=action_id, reason="missing", executed=False)
    revision = library.default(plugin_id) if version is None else library.revision(plugin_id, version)
    if revision is None or revision.state != USABLE:
        return failure("action_unavailable", action_id=action_id, reason="not_usable", executed=False)
    if not entry.enabled or not revision.enabled:
        return failure("action_unavailable", action_id=action_id, reason="disabled", executed=False)
    if entry.kind != "flow":
        # No executor ships with this build: generated code stays closed until isolation passes.
        return failure("execution_unavailable", action_id=action_id, reason="execution_closed", executed=False,
                       next_action="生成代码的执行未开放：运行隔离未通过。草稿、静态检查和差异审阅不受影响。")
    return run_flow(session, library, library.payload(plugin_id, revision.version),
                    action_id=f"library:{plugin_id}@{revision.version}",
                    source_id=args["source_id"], page_id=args["page_id"], params=args.get("params"),
                    trial=bool(args.get("trial")), only=args.get("only"), run_id=args.get("run_id"))


def _blocked_dependencies(library, payload) -> list:
    """Every bound algorithm the run cannot use, with the reason, before anything runs."""
    problems = []
    for step in payload["steps"]:
        parsed = parse_action(step["action"])
        if not parsed:
            continue
        plugin_id, version = parsed
        entry, revision = library.entry(plugin_id), library.revision(plugin_id, version)
        if entry is None or revision is None:
            reason = "missing"
        elif revision.state != USABLE:
            reason = "not_usable"
        elif step.get("digest") != revision.digest:
            reason = "content_mismatch"
        elif not revision.enabled or not entry.enabled:
            reason = "disabled"
        elif plugin_id not in RUNNERS and isolated_runner() is None:
            reason = "execution_unavailable"
        elif plugin_id not in RUNNERS and not _tested(revision):
            reason = "untested"
        else:
            continue
        problems.append({"step": step["id"], "action": step["action"], "reason": reason})
    return problems


def _artifact_exists(session, args, receipt) -> bool:
    """Look for the product of a write whose outcome the host could not confirm."""
    pages = list(receipt.get("new_page_ids") or ())
    if pages:
        return all(session.window.source_manager.owner_of(page) == args.get("source_id") for page in pages)
    filename = args.get("filename")
    return bool(filename and session.directory and (session.directory / filename).is_file())


def _run_step(session, library, step, args, trial) -> dict:
    action, step_id = step["action"], step["id"]
    parsed = parse_action(action)
    if trial and (parsed or action in ("export_1d", "export_map")):
        return {"id": step_id, "action": action, "ok": True, "status": "skipped",
                "receipt": {"ok": True, "trial": True, "filename": args.get("filename")}}
    if parsed:
        try:
            receipt = _run_algorithm(session, library, parsed, args)
        except Rejected as exc:  # the grant ended while this step was being prepared or confirmed
            receipt = exc.receipt()
        except Exception:
            receipt = failure("operation_failed")
    else:
        if trial and action == "run_selection_edc":
            args = dict(args, register=False)
        try:
            receipt = session.step(action, args)
        except Rejected as exc:
            receipt = exc.receipt()
        except Exception:
            receipt = failure("operation_failed")
    if not isinstance(receipt, dict):
        receipt = failure("operation_failed")
    if receipt.get("ok"):
        return {"id": step_id, "action": action, "ok": True, "status": "succeeded", "receipt": receipt,
                "result_page_id": receipt.get("result_page_id"),
                "result_page_ids": list(receipt.get("result_page_ids") or ()),
                "filename": receipt.get("filename")}
    if receipt.get("error_code") == "write_unknown" and _artifact_exists(session, args, receipt):
        pages = list(receipt.get("new_page_ids") or ())
        # The product is there: the host has done the check a later write would wait for.
        session.memory.uncertain = False
        return {"id": step_id, "action": action, "ok": True, "status": "verified",
                "receipt": dict(receipt, ok=True, verified=True),
                "result_page_id": pages[0] if pages else None, "filename": args.get("filename")}
    return {"id": step_id, "action": action, "ok": False, "status": "failed",
            "error_code": receipt.get("error_code"), "requires_user": bool(receipt.get("requires_user")),
            "receipt": receipt}


def _page_ids(results) -> list:
    """Every page a run created, in step order; one step may create several."""
    pages = []
    for item in results:
        for page in list(item.get("result_page_ids") or ()) + [item.get("result_page_id")]:
            if page and page not in pages:
                pages.append(page)
    return pages


def run_flow(session, library, payload, *, action_id, source_id, page_id, params=None, trial=False,
             only=None, run_id=None) -> dict:
    """Validate, bind and run a flow. only=[ids] with run_id redoes just those steps."""
    problems = check_flow(payload, resolve=lambda reference: _resolve(library, reference))
    if problems:
        return failure("invalid_flow", problems=problems[:8], executed=False)
    if source_id not in session.sources:
        return failure("not_authorized", executed=False)
    owner = session.window.source_manager.owner_of(page_id)
    if owner is None:
        return failure("page_not_found", executed=False)
    if owner != source_id:
        return failure("source_page_mismatch", executed=False)
    if "directory" in payload["writes"] and session.directory is None:
        return failure("directory_required", executed=False)
    needs = ("real", "write") if "directory" in payload["writes"] else ("real",)
    missing = grants.missing_scopes(session.scopes, needs)
    if missing:
        return failure("not_authorized", missing_scopes=list(missing), executed=False)
    blocked = _blocked_dependencies(library, payload)
    if blocked:
        return failure("dependency_unavailable", problems=blocked, executed=False)
    values = parameter_values(payload, params)
    inputs = {"source": source_id, "page": page_id}
    steps = payload["steps"]
    previous = session.flow_runs.get(run_id) if run_id else None
    resume = bool(only) and previous is not None
    if only:
        ids = {step["id"] for step in steps}
        if (previous is None or previous["action_id"] != action_id or previous["inputs"] != inputs
                or previous["trial"]):
            return failure("unknown_run", executed=False)
        if any(item not in ids for item in only):
            return failure("unknown_step", executed=False)
        first = min(index for index, step in enumerate(steps) if step["id"] in only)
        if any(step["id"] not in previous["outputs"] for step in steps[:first]):
            return failure("incomplete_run", executed=False)
    outputs = dict(previous["outputs"]) if resume else {}
    base = run_id if run_id else secrets.token_hex(6)
    attempt = previous["attempts"] + 1 if resume else 1
    current = f"{base}.{attempt}" if attempt > 1 else base
    results, failed = [], ""
    for index, step in enumerate(steps):
        if only and step["id"] not in only:
            continue
        try:
            session._check()
        except Rejected:
            results.append({"id": step["id"], "action": step["action"], "ok": False, "status": "failed",
                            "error_code": "revoked", "receipt": {}})
            failed = step["id"]
            break
        try:
            args = bind_step(step, inputs=inputs, params=values, outputs=outputs, run_id=current,
                             known={item["id"] for item in steps})
        except FlowError as exc:
            if trial and exc.code == "missing_output":
                # A trial creates no page, so what needs one is reported as not reached.
                results.extend({"id": item["id"], "action": item["action"], "ok": True, "status": "skipped",
                                "reason": "trial"} for item in steps[index:])
                break
            results.append({"id": step["id"], "action": step["action"], "ok": False, "status": "failed",
                            "error_code": exc.code, "receipt": {}})
            failed = step["id"]
            break
        outcome = _run_step(session, library, step, args, trial)
        results.append(outcome)
        if not outcome["ok"]:
            failed = step["id"]
            break
        outputs[step["id"]] = outcome["receipt"]
    if not failed and only:
        # Redoing one step never completes a flow whose later steps have not run at all.
        for step in steps:
            if step["id"] not in outputs:
                results.append({"id": step["id"], "action": step["action"], "ok": False, "status": "not_run"})
        missing = next((step["id"] for step in steps if step["id"] not in outputs), "")
        failed = missing
    session.flow_runs[base] = {"action_id": action_id, "inputs": inputs, "outputs": outputs,
                               "attempts": attempt, "trial": trial}
    return dict(
        ok=not failed, action_id=action_id, run_id=base, trial=trial, failed_step=failed or None,
        steps=[{key: value for key, value in item.items() if key != "receipt"} for item in results],
        result_page_ids=_page_ids(results),
        files=[item["filename"] for item in results if item.get("filename")],
        next_action=("只补做失败步骤：带 run_id 与 only=[失败步骤编号] 重新调用。" if failed else ""))


def _test_algorithm(session, library, args) -> dict:
    """Run one revision on every declared synthetic sample and compare with expected values."""
    parsed = parse_action(args["action_id"])
    if not parsed:
        return failure("unknown_action", action_id=args["action_id"], executed=False)
    plugin_id, version = parsed
    entry = library.entry(plugin_id)
    revision = None if entry is None or entry.kind != "algorithm" else (
        library.default(plugin_id) if version is None else library.revision(plugin_id, version))
    if revision is None:
        return failure("action_unavailable", action_id=args["action_id"], reason="missing", executed=False)
    declaration = library.payload(plugin_id, revision.version)
    samples = [item for item in declaration.get("samples") or () if isinstance(item, dict)]
    if not samples:
        return failure("no_sample", plugin_id=plugin_id, version=revision.version, executed=False)
    runner = RUNNERS.get(plugin_id) or isolated_runner()
    if runner is None or not hasattr(runner, "run"):
        return failure("execution_unavailable", plugin_id=plugin_id, version=revision.version, executed=False)
    if session.synthetic_tests >= TEST_BUDGET:
        return failure("budget_exhausted", plugin_id=plugin_id, version=revision.version, limit=TEST_BUDGET,
                       executed=False, next_action="本次制作任务的合成测试次数已用完；重新授权后才能继续。")
    session.synthetic_tests += 1
    results, passed = [], True
    for sample in samples:
        name = str(sample.get("name") or "sample")[:40]
        try:
            given = dict(sample.get("params") or {})
            given.update(args.get("params") or {})
            values = parameter_values(declaration, given)
            inputs = {key: np.asarray(value, dtype=np.float64)
                      for key, value in (sample.get("inputs") or {}).items()}
            if _is_volume(declaration):
                # A volume sample names its axes; the runner reads it as one volume.
                volume = {"data": inputs.pop("data"),
                          "axes": [{"role": role, "values": inputs[role], "unit": "", "label": ""}
                                   for role in sample.get("axes") or ()]}
                if "reference" in inputs:
                    volume["reference"] = {"data": inputs.pop("reference"),
                                            "values": inputs.pop("reference_T")}
                outputs = runner.run_volume(declaration, values, volume)
            else:
                outputs = runner.run(declaration, values, inputs)
        except FlowError as exc:
            results.append({"sample": name, "ok": False, "error_code": exc.code})
            passed = False
            continue
        except Rejected as exc:
            results.append({"sample": name, "ok": False, "error_code": exc.code, **exc.details})
            passed = False
            continue
        except Exception:
            results.append({"sample": name, "ok": False, "error_code": "algorithm_failed"})
            passed = False
            continue
        expected = sample.get("expected") or {}
        # One output may be expected by field name; several are expected by output name.
        nested = any(output["name"] in expected for output in outputs)
        differences, same, broken = {}, True, ""
        for output in outputs:
            part = expected.get(output["name"]) if nested else expected
            if not isinstance(part, dict) or not part:
                broken = str(output["name"])[:40]
                break
            for field, want in part.items():
                key = f"{output['name']}.{field}" if nested else str(field)
                if field not in output["arrays"]:
                    broken = key[:40]
                    break
                try:
                    wanted = np.asarray(want, dtype=np.float64)
                    got = np.asarray(output["arrays"][field], dtype=np.float64)
                except (TypeError, ValueError):
                    broken = key[:40]
                    break
                if wanted.shape != got.shape:
                    same = False
                    differences[key] = {"matches": False, "shape": list(got.shape),
                                       "expected_shape": list(wanted.shape)}
                    continue
                delta = np.abs(got - wanted)
                matched = bool(np.allclose(got, wanted, rtol=1e-6, atol=1e-9, equal_nan=True))
                same = same and matched
                finite = delta[np.isfinite(delta)]
                differences[key] = {"matches": matched,
                                  "max_abs_difference": float(finite.max()) if finite.size else None}
            if broken:
                break
        if broken:
            results.append({"sample": name, "ok": False, "error_code": "invalid_expected",
                            "field": broken})
            passed = False
            continue
        passed = passed and same
        results.append({"sample": name, "ok": same, "differences": differences})
    library.record_test(plugin_id, revision.version, {"test": {"passed": passed, "samples": results}})
    # Only a revision that also passed the static check may replace the last usable one.
    published = passed and revision.state == USABLE
    if published:
        library.set_default(plugin_id, revision.version)
    default = library.default(plugin_id)
    if published:
        next_action = ""
    elif passed:
        next_action = "先运行 validate_draft 完成静态检查，再重测以发布该修订。"
    else:
        next_action = "对照差异修改算法，保存为新修订后重测。"
    return dict(ok=passed, plugin_id=plugin_id, version=revision.version, digest=revision.digest,
                state=revision.state, samples=results,
                default_version=default.version if default is not None else None,
                error_code=None if passed else "test_failed", next_action=next_action)


def _run_algorithm(session, library, parsed, args) -> dict:
    plugin_id, version = parsed
    runner = RUNNERS.get(plugin_id) or isolated_runner()
    if runner is None:
        return failure("execution_unavailable", plugin_id=plugin_id, version=version, executed=False,
                       next_action="生成代码的执行未开放：运行隔离未通过。草稿、静态检查和差异审阅不受影响。")
    revision = library.revision(plugin_id, version)
    if revision is None:
        return failure("action_unavailable", plugin_id=plugin_id, version=version, reason="missing",
                       executed=False)
    if plugin_id not in RUNNERS and not _tested(revision):
        return failure("execution_unavailable", plugin_id=plugin_id, version=version, reason="untested",
                       executed=False, next_action="该修订尚未通过合成测试：先运行 test_algorithm。")
    declaration = library.payload(plugin_id, version)
    if _is_volume(declaration):
        return failure("execution_unavailable", plugin_id=plugin_id, version=version,
                       reason="volume_action", executed=False,
                       next_action="体积算法读取整个数据源，请用 run_volume_action 运行。")
    try:
        params = parameter_values(declaration, {key: value for key, value in args.items()
                                                if key not in ("source_id", "page_id", "request_id")})
    except FlowError as exc:
        return failure("invalid_parameters", field=exc.field, reason=exc.code, executed=False, **exc.details)
    try:
        target = resolve_target(session.window, EdcAnalysisRequest(args["source_id"], args["page_id"]))
    except Exception:
        return failure("source_page_mismatch", executed=False)
    if plugin_id not in RUNNERS:
        # Only the restricted process executes generated code, so only that path is described,
        # confirmed and checked against the page's axes. A runner the host registered is a
        # fixed action, like any built-in analysis. The page's own record and the source's axis
        # metadata are enough to describe the run; a unit the page does not have is refused
        # before the user is asked anything.
        try:
            axes = page_axes(session.window, target)
            check_units(declaration, axes)
        except Rejected as exc:
            return exc.receipt()
        except Exception:
            return failure("source_page_mismatch", executed=False)
        detail = {"action": f"library:{plugin_id}@{version}", "digest": revision.digest,
                  "test": revision.record.get("test"), "source_id": args["source_id"],
                  "page_id": args["page_id"], "page_title": axes["page_title"],
                  "page_kind": axes["page_kind"],
                  "axes": {"x": f"{axes['x_label']}（{axes['x_unit'] or '无单位'}）",
                           "y": f"{axes['y_label']}（{axes['y_unit'] or '无单位'}）"},
                  "params": params, "outputs": declaration.get("outputs"),
                  "source": str(declaration.get("source") or ""),
                  "input": "页面二维数据（只读）"}
        # Measured values are not read before the user confirms this revision, page and parameters.
        if not session.confirm or not session.confirm("run_algorithm", detail):
            return failure("declined", executed=False)
        session._check()
    analysis = {"plugin_id": plugin_id, "plugin_version": str(version), "params": params,
                "source_page_id": target.spec.page_id, "source_title": target.spec.title,
                "scope_id": target.spec.data_scope_id,
                "title": str(declaration.get("name") or "算法结果")}
    try:
        results = runner(declaration, revision.as_dict(), params, target, session.window)
        pages = register_outputs(session.window, target, results, analysis)
    except Rejected as exc:
        return exc.receipt()
    except Exception:
        return failure("algorithm_failed", plugin_id=plugin_id, version=version, executed=False)
    return dict(ok=True, result_page_id=pages[0]["page_id"],
                result_page_ids=[page["page_id"] for page in pages],
                pages={page["name"]: page["page_id"] for page in pages},
                plugin_id=plugin_id, version=version, digest=revision.digest)


#: One volume run may take an hour; one chunk of it may take two minutes.
VOLUME_TIMEOUT = 3600.0
CHUNK_TIMEOUT = 120.0


def _is_volume(declaration) -> bool:
    """Whether every declared output is a volume: such an algorithm reads the source itself."""
    kinds = [item.get("kind") for item in declaration.get("outputs") or () if isinstance(item, dict)]
    return bool(kinds) and all(kind in VOLUME_KINDS for kind in kinds)


def select_frames(volume, frames=None, reference=None):
    """The approved scan frames as one volume, and the reference frames beside it.

    Frames are scan-axis indices in the order the user approved them, with the source's
    own coordinates. Nothing is summed or reordered before the algorithm sees the data.
    """
    axes = {axis["role"]: axis for axis in volume["axes"]}
    if "T" not in axes:
        if frames or reference:
            raise Rejected("invalid_range", role="T", reason="no_scan_axis")
        return volume, None
    data, values = volume["data"], np.asarray(axes["T"]["values"])
    size = int(values.size)

    def pick(selection, role):
        if selection is None:
            return list(range(size))
        if (not isinstance(selection, list) or not selection
                or any(isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < size
                       for item in selection)
                or len(set(selection)) != len(selection)):
            raise Rejected("invalid_range", role=role, reason="frames")
        return list(selection)

    chosen = pick(frames, "T")
    selected = {**volume, "data": np.ascontiguousarray(data[..., chosen]),
                "axes": [dict(axis, values=axis["values"][chosen]) if axis["role"] == "T" else dict(axis)
                         for axis in volume["axes"]]}
    if reference is None:
        return selected, None
    wanted = pick(reference, "R")
    return selected, {"data": np.ascontiguousarray(data[..., wanted]), "values": values[wanted]}


def _gui_bridge():
    """A bridge that runs one call on the thread it was created on: the GUI thread."""
    from PyQt5.QtCore import QObject, pyqtSignal

    class Bridge(QObject):
        requested = pyqtSignal(object)

        def __init__(self):
            super().__init__()
            self.requested.connect(self._run)

        @staticmethod
        def _run(job):
            job()

    return Bridge()


def _on_gui_thread(bridge, call):
    """Run one host call on the GUI thread and wait for it; a worker must not touch Qt."""
    box, finished = {}, threading.Event()

    def job():
        try:
            box["value"] = call()
        except BaseException as error:  # carried back to the waiting thread
            box["error"] = error
        finally:
            finished.set()

    bridge.requested.emit(job)
    if not finished.wait(VOLUME_TIMEOUT):
        raise Rejected("open_failed", reason="timeout")
    if "error" in box:
        raise box["error"]
    return box["value"]


def _watch_stop(task, runner):
    """Terminate the child as soon as the task is stopped."""
    while task.state == "running":
        if task.stopped():
            runner.abort()
            return
        time.sleep(0.05)


def _volume_worker(session, bridge, task, task_id, plugin_id, revision, declaration, params, volume,
                   source_id, filename):
    """Run the chunks, commit the file and open it; a stopped task keeps nothing."""
    from bandscope.app.agent_worker import IsolatedRunner
    from bandscope.app.volume_results import commit_volume, open_volume

    runner = IsolatedRunner(timeout=CHUNK_TIMEOUT)
    threading.Thread(target=_watch_stop, args=(task, runner), daemon=True).start()
    try:
        results = runner.run_volume(declaration, params, volume, task=task)
        scan = next((axis for axis in volume["axes"] if axis["role"] == "T"), None)
        committed = commit_volume(
            results[0], directory=session.directory, filename=filename, task=task,
            analysis={"plugin_id": plugin_id, "plugin_version": str(revision.version), "params": params,
                      "source_id": str(source_id), "title": str(declaration.get("name") or "算法结果"),
                      "scan_points": [] if scan is None else [float(value) for value in scan["values"]]})
        outcome = _on_gui_thread(
            bridge, lambda: open_volume(session.window, committed["path"], committed["saved"]))
        if not task.finish("succeeded"):
            return  # stopped meanwhile: the outcome is discarded
        session.task_results[task_id] = outcome
    except Rejected as exc:
        task.finish("cancelled" if exc.code == "task_stopped" else "failed", exc.code)
    except Exception:
        task.finish("failed", "volume_failed")
    finally:
        runner.close()


def _run_volume_action(session, library, args) -> dict:
    """Start a volume algorithm on an authorised source as a background task."""
    from bandscope.app.agent_volume import check_resources, estimate_resources, volume_items
    from bandscope.app.volume_source import authorized_volume

    parsed = parse_action(args["action_id"])
    if not parsed:
        return failure("unknown_action", action_id=args["action_id"], executed=False)
    plugin_id, version = parsed
    entry = library.entry(plugin_id)
    revision = None if entry is None or entry.kind != "algorithm" else (
        library.revision(plugin_id, version) if version is not None else library.default(plugin_id))
    if revision is None or revision.state != USABLE or not revision.enabled or not entry.enabled:
        return failure("action_unavailable", action_id=args["action_id"], reason="not_usable", executed=False)
    if isolated_runner() is None:
        return failure("execution_unavailable", action_id=args["action_id"], reason="execution_closed",
                       executed=False, next_action="生成代码的执行未开放：运行隔离未通过。")
    if not _tested(revision):
        return failure("execution_unavailable", action_id=args["action_id"], reason="untested",
                       executed=False, next_action="该修订尚未通过合成测试：先运行 test_algorithm。")
    if session.directory is None:
        return failure("directory_required", executed=False)
    if (session.directory / str(args["filename"])).exists():
        # Nothing is computed for a file that is already there; the commit never overwrites either.
        return failure("exists", path=str(session.directory / args["filename"]), executed=False)
    declaration = library.payload(plugin_id, revision.version)
    try:
        params = parameter_values(declaration, args.get("params") or {})
        source = authorized_volume(session.window, args["source_id"], args.get("ranges"))
        volume, reference = select_frames(source, args.get("frames"), args.get("reference"))
        if reference is not None:
            volume["reference"] = reference
        estimate = estimate_resources(volume, volume_items(declaration), session.directory)
        check_resources(estimate)
    except FlowError as exc:
        return failure("invalid_parameters", field=exc.field, reason=exc.code, executed=False, **exc.details)
    except Rejected as exc:
        return exc.receipt()
    except Exception:
        return failure("source_unavailable", executed=False)
    scan = next((axis for axis in volume["axes"] if axis["role"] == "T"), None)
    detail = {"action": f"library:{plugin_id}@{revision.version}", "digest": revision.digest,
              "test": revision.record.get("test"), "source_id": args["source_id"],
              "axes": [f"{axis['role']} {axis['label']}（{axis['unit'] or '无单位'}）{len(axis['values'])} 点"
                       for axis in volume["axes"]],
              "scan_points": [] if scan is None else [float(value) for value in scan["values"]],
              "reference_points": [] if reference is None else [float(value) for value in reference["values"]],
              "ranges": source["ranges"], "params": params, "outputs": declaration.get("outputs"),
              "joint": declaration.get("joint") is True,
              "filename": args["filename"], "directory": str(session.directory),
              "estimate": estimate, "source": str(declaration.get("source") or "")}
    # The source's data is not read into the restricted process before this confirmation.
    if not session.confirm or not session.confirm("run_volume", detail):
        return failure("declined", executed=False)
    session._check()
    task_id = "volume-" + secrets.token_hex(6)
    task = session.tasks.start(task_id, timeout=VOLUME_TIMEOUT)
    threading.Thread(
        target=_volume_worker,
        args=(session, _gui_bridge(), task, task_id, plugin_id, revision, declaration, params, volume,
              args["source_id"], args["filename"]),
        daemon=True).start()
    return dict(ok=True, task_id=task_id, state=task.state, estimate=estimate)
