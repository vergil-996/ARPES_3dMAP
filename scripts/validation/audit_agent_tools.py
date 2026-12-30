"""Offline catalog and optional real-data check. Run with python -m scripts.validation.audit_agent_tools."""
import argparse
from types import SimpleNamespace
import json
import os
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QSettings
from PyQt5.QtWidgets import QApplication
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.controller import _DEFERRED_TOOLS
from bandscope.builtin.agent.mcp import Protocol, wire_name
from bandscope.builtin.agent.tools import toolset
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.manifest import load_manifest_dir

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / ".local/outputs"

# Reviewed against the 2.2.2 (7bcb6527) catalog. Adding a native tool does not
# implicitly make it part of the external API. Keep this independent of TOOLS.
MCP_NATIVE = frozenset({
    "get_workspace", "describe_page", "observe_plot", "measure", "preview", "commit_result",
    "inspect_controls", "operate_control", "run_selection_edc", "manage_view", "create_result",
    "export_1d", "export_map", "list_page_types", "list_plugin_actions", "describe_plugin_action",
    "run_plugin_action", "inspect_plugin_contracts", "query_plugin_api", "list_projects",
    "find_project", "read_project_file", "write_project_file", "delete_project_file", "diff_project",
    "check_project", "test_project", "test_plugin_interaction", "load_project", "reload_project",
    "rollback_project", "request_install_project", "run_oneshot_code", "task_status", "task_stop",
    "ask_user", "present_plan", "update_goal", "propose_skill",
})
LEGACY_OFFICIAL = {
    "flat_band_opacity": {"flat_band_opacity:set_state", "flat_band_opacity:clear"},
    "integral_demo": {"integral_demo:analyze", "integral_demo:cancel"},
    "edc_waterfall": {"edc_waterfall:create"},
    "voxel_swarm_intro": {"voxel_swarm_intro:set_params", "voxel_swarm_intro:clear_overlays"},
}
# All seven 2.2.2 commands accepted an empty object. These three also
# accepted named options, which must remain usable after a provider upgrade.
LEGACY_ARGUMENTS = {
    "flat_band_opacity:set_state": ({"state": {"enabled": False}},),
    "integral_demo:analyze": ({"axis": "x"}, {"axis": "y"}),
    "voxel_swarm_intro:set_params": ({"params": {}},),
}


def _expected_scopes(manifest):
    """Read author declarations, never the runtime's visibility decision."""
    owner = manifest["id"]
    actions = manifest.get("contributes", {}).get("agent_tools", [])
    policy = manifest.get("action_access")
    if policy is None:
        assert owner.startswith("builtin."), f"{owner}: missing versioned scope declaration"
        return {name: "external" for name in actions}
    assert policy["version"] == 1, owner
    scopes = {name: policy["actions"].get(name, "manual") for name in actions}
    for name in LEGACY_OFFICIAL.get(owner, ()):
        assert scopes.get(name) == "external", f"{owner}: lost legacy action {name}"
    return scopes


def _check_projection(agent, expected, label):
    mcp = agent.catalog_for_mcp()
    assert set(mcp) == expected, (label, "missing", expected - set(mcp), "unexpected", set(mcp) - expected)
    assert "search_project_files" not in mcp and "edit_project_file" not in mcp
    read = mcp["read_project_file"]["inputSchema"]
    assert set(read["properties"]) == {"project_id", "path"}
    assert read["required"] == ["project_id", "path"] and read["additionalProperties"] is False
    return mcp


def _check_protocol(agent, expected):
    """Compare both name alphabets through a synthetic locally approved connection."""
    for version in ("2025-06-18", "2025-11-25"):
        protocol = Protocol(agent.pair_mcp_session, lambda *_: None)
        try:
            init = protocol.receive({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "offline-audit", "version": "1"},
                           "protocolVersion": version, "capabilities": {}},
            })
            assert init["result"]["protocolVersion"] == version
            protocol.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
            response = protocol.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            items = response["result"]["tools"]
            projected = {item["name"]: item["inputSchema"] for item in items}
            names = {wire_name(name) if version == "2025-11-25" else name: name for name in expected}
            assert len(items) == len(projected) == len(names) == len(expected)
            assert set(names) == set(projected), (version, set(projected) ^ set(names))
            for visible, name in names.items():
                assert projected[visible] == expected[name]["inputSchema"], (version, name)
        finally:
            if protocol.session:
                protocol.session.revoke()


def audit(kernel, agent):
    modes = {f"{mode}/{skill or 'default'}": toolset(mode, skill, oneshot=True)
             for mode in ("analysis", "authoring") for skill in (None, "plan", "goal")}
    manifests = {}
    scopes = {}
    profiles = {}
    external = {}
    for root in (ROOT / "bandscope/builtin", ROOT / "plugins"):
        for path in sorted(root.glob("*/plugin.json")):
            raw = json.loads(path.read_text(encoding="utf-8"))
            if root.name == "plugins":
                if path.parent.name not in LEGACY_OFFICIAL:
                    continue
                manifest = load_manifest_dir(path.parent).manifest
                kernel.activate_manifest(manifest, path.parent)
                external[manifest.id] = (manifest, path.parent)
            manifests[raw["id"]] = raw.get("contributes", {}).get("agent_tools", [])
            scopes.update(_expected_scopes(raw))
        expected = MCP_NATIVE | {name for name, scope in scopes.items() if scope == "external"}
        mcp = _check_projection(agent, expected, root.name)
        _check_protocol(agent, mcp)
        profiles[root.name] = {"plugins": sorted(manifests), "expected_mcp": sorted(expected)}
    assert set(external) == set(LEGACY_OFFICIAL)
    catalog = agent.catalog()
    rows = {}
    declared = Counter(tool for ids in manifests.values() for tool in ids)
    if any(n != 1 for n in declared.values()):
        raise ValueError("Duplicate tool IDs")
    providers = {tool: owner for owner, ids in manifests.items() for tool in ids}
    registrations = list(kernel.extensions.records("agent.tools"))
    registered = {record.item.tool_id: record.owner_plugin_id for record in registrations}
    assert len(registered) == len(registrations), "Duplicate active tool IDs"
    assert registered == providers, (registered.items() ^ providers.items())
    for owner, ids in LEGACY_OFFICIAL.items():
        for name in ids:
            assert providers[name] == owner and catalog[name]["contribution"].command_id == name
            assert catalog[name]["op_class"].value == "project_edit", name
            for payload in ({}, *LEGACY_ARGUMENTS.get(name, ())):
                catalog[name]["tool"].validate(payload)
    for owner, (manifest, folder) in external.items():
        assert kernel.deactivate_plugin(owner)
        assert set(agent.catalog()).isdisjoint(manifests[owner])
        _check_projection(agent, expected - set(manifests[owner]), owner + " disabled")
        kernel.activate_manifest(manifest, folder)
        assert set(agent.catalog()) == set(catalog)
        _check_projection(agent, expected, owner + " reloaded")
    internal = {name for name, scope in scopes.items() if scope in ("internal", "external")}
    assert internal == {name for name, item in catalog.items() if item["contribution"]}
    assert expected <= set(catalog)
    assert len(manifests) == 19
    for name, item in catalog.items():
        plugin = item["contribution"]
        spec = item["tool"]
        if name == "read_project_file":
            legacy_props = {k: v for k, v in spec.properties.items() if k in ("project_id", "path")}
            assert mcp[name]["inputSchema"]["properties"] == legacy_props
            assert mcp[name]["inputSchema"]["required"] == ["project_id", "path"]
            assert mcp[name]["inputSchema"]["additionalProperties"] is False
        elif name in expected:
            assert mcp[name]["inputSchema"] == spec.schema()
        if not plugin and not spec.interaction and name != "run_plugin_action":
            assert callable(getattr(agent, "_tool_" + name, None)), name
        try:
            spec.validate({"_unexpected_field": True})
        except Exception as exc:
            # Kernel-loaded plugins have an isolated class identity.
            if getattr(exc, "code", None) != "invalid_arguments":
                raise
        else:
            raise ValueError("Unknown field not rejected: " + name)
        rows[name] = dict(source=item["source"], provider=providers.get(name, "builtin.agent"),
                          authorization=item["op_class"].value,
                          modes=[k for k, v in modes.items() if (("run_plugin_action" if plugin else name) in v)],
                          mcp=name in mcp, mcp_name=wire_name(name) if name in mcp else None,
                          schema=spec.schema(), description=spec.description,
                          contribution=plugin.to_dict() if plugin else None,
                          dispatch=(plugin.command_id or "handler") if plugin else
                          ("interaction" if spec.interaction else "runtime"),
                          request_id=("wrapper or MCP _meta.bandscope/request_id" if plugin
                                      else "request_id" in spec.properties),
                          execution="background" if name in _DEFERRED_TOOLS else "caller",
                          verification="registration, MCP schema, unexpected field rejection")
    report = dict(manifests=manifests, profiles=profiles, declared_scopes=scopes, tools=rows,
                  missing=sorted(set(declared) - set(registered)))
    (OUTPUT / "agent-catalog.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(len(manifests), "plugins,", len(rows), "tools, missing:", report["missing"])


def check_wse2(agent, root, app):
    """Fixed independent reference window from the 2026-12-12 handoff. No model or network."""
    import numpy as np

    path = root / "reference.npz"
    with np.load(ROOT / ".local/data/WSe2_step.npz") as source:
        frame = int(np.flatnonzero(source["time"] == 0)[0])
        volume = source["sample"][..., frame]
        x, y = source["kx"], source["ky"]
        np.savez(path, sample=volume, kx=x, ky=y, axis_order=source["axis_order"][:3],
                 axis_mapping_version=source["axis_mapping_version"])
    loaded = agent.shell.execute_command("builtin.data.load_source", path=str(path))
    assert loaded.ok and loaded.result.ok
    source_id = agent.workspace.list_sources()[0].source_id
    page = agent.workspace.create_page("builtin:home", source_id=source_id, title="Reference",
                                       params={}, open_view=True, activate=True)
    assert page.ok
    app.processEvents()
    agent.set_authorization_level("auto")

    agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
    agent.config.model_fetcher = lambda key, endpoint: []
    agent.config.set_unsaved(Provider("0" * 16, "offline", "http://localhost", "deepseek-flash", ""))
    ctrl = agent.controller()

    def call(name, *, expect_error=None, **params):
        # Pass through admission, jobs, authorization, receipt compression and actual chat history.
        replies = []
        call_id = "offline-" + str(len(ctrl.session.messages))

        def offline(settings, body, timeout, on_delta=None):
            message = {"role": "assistant", "content": ""}
            if body["messages"][-1]["role"] == "tool":
                returned = body["messages"][-1]
                assert returned["tool_call_id"] == call_id
                replies.append(json.loads(returned["content"]))
                message["content"] = "已收到回执"
                finish = "stop"
            else:
                message["tool_calls"] = [{"id": call_id, "type": "function",
                    "function": {"name": name, "arguments": json.dumps(params)}}]
                finish = "tool_calls"
            return {"choices": [{"message": message, "finish_reason": finish}]}

        ctrl.transport = offline
        ctrl.send("离线验证 " + name)
        if ctrl.wait_idle(30) != "idle" or len(replies) != 1:
            raise RuntimeError((name, ctrl.last_error))
        receipt = replies[0]
        if expect_error is not None:
            assert not receipt["ok"] and receipt.get("error_code") == expect_error, (name, receipt.get("error_code"))
        elif not receipt["ok"]:
            raise RuntimeError((name, receipt.get("error_code"), receipt.get("message")))
        return receipt

    # Model the user's source selection separately from tool authorization.
    agent.toggle_source(ctrl.session_id, source_id, False)
    denied = call("inspect_controls", page_id=page.page_id, section="main", expect_error="not_authorized")
    assert not denied.get("controls")
    agent.toggle_source(ctrl.session_id, source_id, True)
    call("inspect_controls", source_id=source_id, page_id=page.page_id, section="main")
    call("get_workspace")
    call("describe_page", page_id=page.page_id)
    call("measure", page_id=page.page_id, operation="profile", axis="E")
    result = call("measure", page_id=page.page_id, axis="E", operation="peaks",
                  min_distance=18, ranges={"E": [96, 100]})
    reference = np.array([[.11, 1.26], [.20, -1.18], [1.03, .76], [1.08, -.70],
                          [-1.03, .50], [-1.00, -.56]])
    boxes, windows, matches = [], [], []
    for peak in result["measured"]["peaks"][:6]:
        i, j = (peak["indices"][k] for k in ("X", "Y"))
        assert peak["value"] == float(volume[i, j, 96:101].sum())
        np.testing.assert_allclose([peak["coordinates"][k] for k in ("X", "Y")], [x[i], y[j]])
        distances = np.linalg.norm(reference - [x[i], y[j]], axis=1)
        assert distances.min() < .18, (i, j, distances.min())
        matches.append(int(distances.argmin()))
        windows.append([i-7, i+7, j-7, j+7])
    assert sorted(matches) == list(range(6))
    grouped = call("measure", page_id=page.page_id, operation="peaks", axis="E", boxes=windows,
                   grouped=True, layers=[96, 97, 98])
    for group in grouped["measured"]["groups"]:
        a, b, c, d = windows[group["box"]-1]
        assert group["peaks"][0]["value"] == float(volume[a:b+1, c:d+1, group["layer"]].max())
        if group["layer"] == 97:
            coords = group["coordinate_ranges"]
            boxes.append(coords["X"] + coords["Y"] + [96, 100])
    write = call("run_plugin_action", request_id="reference-add", tool_id="builtin.crop_selection:add_selection",
                 params=dict(page_id=page.page_id, view_id=page.view_id,
                             revision=result["revision"], batch_bounds=boxes))
    read = call("run_plugin_action", request_id="reference-read", tool_id="builtin.crop_selection:list_selections",
                params={"view_id": page.view_id})
    entries = read["result"]["entries"]
    assert [e["selection_id"] for e in entries] == write["result"]["selection_ids"]
    np.testing.assert_allclose([e["selection"]["bounds"] for e in entries], boxes)
    (OUTPUT / "agent-wse2.json").write_text(json.dumps(dict(frame=frame, reference_matches=matches,
        controls_before=denied["error_code"], controls_after="ok",
        peaks=result["measured"]["peaks"][:6], entries=entries), indent=2), encoding="utf-8")
    # Plot the coordinates read back from the plugin, not the requested rectangles.
    from matplotlib.figure import Figure
    from matplotlib.patches import Rectangle

    fig = Figure(figsize=(7, 7), layout="constrained")
    ax = fig.subplots()
    intensity = volume[:, :, 96:101].sum(axis=2)
    ax.pcolormesh(x, y, intensity.T, shading="nearest", cmap="magma", vmax=np.percentile(intensity, 99.9))
    ax.set_aspect("equal")
    ax.set(xlabel="kx (Å⁻¹)", ylabel="ky (Å⁻¹)", title="WSe₂   /   0 fs   /   E indices 96–100")
    for entry in entries:
        a, b, c, d = entry["selection"]["bounds"][:4]
        ax.add_patch(Rectangle((a, c), b-a, d-c, fill=False, edgecolor="#77f9ff", lw=1.5))
        ax.text((a+b)/2, d+.04, "Z" + str(entry["selection_id"]), color="#77f9ff", ha="center")
    fig.savefig(OUTPUT / "agent-wse2.png", dpi=140)
    print("0 fs, E indices 96-100: 6 distinct reference regions, 18 layer checks, 6 boxes verified")


def main():
    os.environ["BANDSCOPE_SMOKE"] = "1"
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    parser = argparse.ArgumentParser()
    parser.add_argument("--wse2", action="store_true")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tmp)
        (root / "settings").mkdir()
        (root / "settings/builtin.data.json").write_text(json.dumps({"derived_root": str(root / "derived")}))
        kernel = KernelRuntime(data_root=root)
        try:
            receipt = kernel.boot()
            if not receipt.ok:
                raise RuntimeError(receipt.to_dict())
            agent = kernel.active_instance("builtin.agent").plugin.runtime
            audit(kernel, agent)
            if args.wse2:
                check_wse2(agent, root, app)
        finally:
            kernel.shutdown()
            app.processEvents()


if __name__ == "__main__":
    main()
