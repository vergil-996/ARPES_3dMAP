"""Render a scene in a disposable native BandScope window and check a recipe round trip.

Run as a module. Supply --params with a JSON export for offline replay or
--live to send the castle request to the saved official deepseek-flash profile.
Only the latter makes model calls. Neither path opens an experimental file.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import tempfile
import time

from .agent_stress.author import host
from .agent_stress.live import FINISHED, _trail


PROMPT = "新生成一个视图，画一个3D欧洲中世纪城堡"
KIND = "builtin:generic_scene3d"


def _settle(app, seconds=0.6):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        app.processEvents()
        time.sleep(0.01)


def _create(h, args):
    ctrl = h.dlg.controller
    agent = h.agent
    agent.set_authorization_level("auto")
    assert ctrl.session.work_mode == "analysis"
    if args.params:
        params = json.loads(args.params.read_text(encoding="utf-8"))
        result = agent.execute_tool(
            "create_result", {"request_id": "scene-replay", "page_kind": KIND,
                              "params": params, "title": args.title,
                              "open_view": True, "activate": True},
            session_id=ctrl.session.id,
        )
        assert result.get("ok") and result.get("view_opened"), result
        return {"mode": "analysis", "input": "replay", "page_id": result["page_id"]}

    agent.config.set_limits(steps=12)
    ctrl.set_effort("high")
    result = ctrl.send(PROMPT, wait=False)
    assert result.get("ok"), result.get("error_code")
    start = time.monotonic()
    seen = 0
    while ctrl.state not in FINISHED:
        h.app.processEvents()
        ctrl.tick()
        if time.monotonic() - start > 300:
            ctrl.stop()
            raise TimeoutError("Timed out waiting for an analysis result")
        for entry in ctrl.session.entries[seen:]:
            if entry.get("kind") == "tool":
                result = entry.get("result") or {}
                print(entry["name"], result.get("ok"), result.get("message", "")[:200], flush=True)
        seen = len(ctrl.session.entries)
        time.sleep(0.02)
    calls, usage = _trail(ctrl)
    report = {"mode": ctrl.session.work_mode, "input": PROMPT, "state": ctrl.state,
              "model": "deepseek-flash", "elapsed": round(time.monotonic() - start, 2),
              "calls": [{"name": c["name"], "ok": c["ok"], "error": c["error"]} for c in calls],
              "usage": usage}
    (args.out / "turn.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    assert report["mode"] == "analysis" and ctrl.state == "idle", report["state"]
    assert any(c["name"] == "create_result" and c["ok"] for c in calls), report["calls"]
    return report


def _capture(h, path):
    import numpy as np
    _settle(h.app)
    plotters = [w for w in h.app.allWidgets()
                if w.isVisible() and w.objectName() == "bandscope_scene3d_plotter"]
    assert len(plotters) == 1, len(plotters)
    plotter = plotters[0]
    plotter.render()
    _settle(h.app, 0.2)
    image = plotter.screenshot(str(path))
    assert image.shape[0] >= 200 and float(np.std(image[:, :, :3], axis=(0, 1)).max()) > 2
    return plotter, image


def _exercise(h, args):
    import numpy as np
    ws = h.kernel.services.lookup("core.workspace")
    persist = h.kernel.services.lookup("core.persistence")
    export = h.kernel.services.lookup("core.export")
    window = h.kernel.services.lookup("core.shell").ensure_window()
    window.resize(1520, 980)
    h.dlg.hide()
    _settle(h.app)
    assert not ws.list_sources()
    report = _create(h, args)
    _settle(h.app)
    page = ws.active_page()
    assert page and page.page_kind == KIND and not page.source_id, page and page.page_kind
    scene = page.provenance["params"]["scene"]
    report.update(title=page.title, objects=len(scene["objects"]),
                  instances=sum(o.get("repeat", {}).get("count", 1) for o in scene["objects"]))
    plotter, initial = _capture(h, args.out / "native.png")
    report["native_size"] = list(initial.shape[:2][::-1])
    recipe = args.out / "castle.bsview.json"
    saved = persist.save_recipe(str(recipe), page_id=page.page_id)
    assert saved.ok, saved
    for fmt in ("json", "png"):
        result = export.export_page(page.page_id, fmt, str(args.out / ("scene." + fmt)))
        assert result.ok, result
    snapshot = json.loads((args.out / "scene.json").read_text(encoding="utf-8"))["scene"]
    assert snapshot["objects"] == scene["objects"]
    pose = np.array(list(plotter.camera_position))
    # Exercise the same public action as a follow-up request, without another
    # model round trip. Do not change the delivered front view in the recipe.
    action = h.agent.execute_tool("run_plugin_action", {
        "tool_id": "builtin.display_controls:set_camera_pose",
        "request_id": "verify-scene-camera",
        "params": {"page_id": page.page_id, "azimuth": -128, "elevation": 32},
    }, session_id=h.dlg.controller.session.id)
    assert action.get("ok"), action
    _, rotated = _capture(h, args.out / "rotated.png")
    assert not np.allclose(np.array(list(plotter.camera_position)), pose)
    assert not np.array_equal(initial, rotated)
    assert ws.close_view(ws.active_view().view_id).ok
    _settle(h.app)
    restored = persist.load_recipe(str(recipe))
    assert restored.ok, restored
    _settle(h.app)
    reopened = ws.active_page()
    assert reopened.page_id != page.page_id and reopened.provenance["params"]["scene"] == snapshot
    plotter, after = _capture(h, args.out / "restored.png")
    np.testing.assert_allclose(np.asarray(list(plotter.camera_position)), pose, atol=1e-5)
    report.update(verified=["native", "camera", "png", "json", "recipe"],
                  same_pixels=np.array_equal(initial, after))
    (args.out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PASS", report["title"], report["instances"], report["native_size"], flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--params", type=Path)
    parser.add_argument("--title", default="欧洲中世纪城堡")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    os.environ["QT_QPA_PLATFORM"] = "windows"
    if args.live:
        os.environ["BANDSCOPE_STRESS_MODEL"] = "deepseek-flash"
    with tempfile.TemporaryDirectory() as folder, host(Path(folder), live=args.live, show_window=True) as h:
        assert h.app.platformName() == "windows"
        _exercise(h, args)


if __name__ == "__main__":
    main()
