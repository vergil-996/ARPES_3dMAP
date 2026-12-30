"""Exercise previously reviewed sources in a disposable BandScope host.

This command runs Python code. Only use it after reading the three files and
pinning their SHA-256 hashes independently. A review file isn't a sandbox.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

from .grade import matches
from .scenarios import scenario


def stage_reviewed(source: Path, dest: Path, review: dict):
    names = {"analysis.py", "entry.py", "plugin.json"}
    if review.get("ok") is not True or set(review["files"]) != names:
        raise ValueError("Review required for each file")
    contents = {name: (source / name).read_bytes() for name in names}
    if {name: hashlib.sha256(b).hexdigest() for name, b in contents.items()} != review["files"]:
        raise ValueError("Source changed after review")
    manifest = json.loads(contents["plugin.json"])
    pid = "stress_" + source.name.lower()
    contributions = {key: value for key, value in manifest["contributes"].items() if value != []}
    if (manifest["id"] != pid or manifest["entry_point"] != "entry:Plugin" or
            manifest["action_access"] != {"version": 1, "actions": {}} or
            contributions != {"agent_tools": [pid + ":analyze"]} or
            manifest.get("provides_services") or manifest.get("consumes_services") or
            manifest.get("extensions") or set(manifest.get("permissions", [])) - {"read_data"}):
        raise ValueError("Unexpected contribution or access scope")
    dest.mkdir()
    for name, b in contents.items():
        (dest / name).write_bytes(b)


def exercise(kernel, client, dest, index):
    from bandscope.contracts.services import EXT_AGENT_TOOLS
    from bandscope.kernel.projects import compute_tree_digest

    pid, tool = dest.name, dest.name + ":analyze"

    def registrations():
        return [c for c in client.contributions(EXT_AGENT_TOOLS) if c.tool_id == tool]

    digest = compute_tree_digest(dest)
    trials = kernel._trial_manager()
    loaded = trials.load(dest, plugin_id=pid, confirmed_content_sha256=digest)
    record = {"digest": digest, "loaded": loaded.ok, "code": loaded.code, "cases": [], "schema": []}
    if not loaded.ok:
        return record
    try:
        entries = registrations()
        record["registered"] = len(entries)
        if len(entries) == 1:
            # Inspect parameter compatibility independently. Do not grant the
            # model the right to invoke a manual-only contribution.
            agent = kernel.active_instance("builtin.agent").plugin.runtime
            record["manual"] = tool not in agent.catalog() and tool not in agent.mcp_tools()
            record["read_only"] = entries[0].to_dict()["op_class"] == "read"
            spec = agent._tool_from_contribution(entries[0])
            for variant in range(3):
                problem = scenario(index, variant)
                try:
                    spec.validate({"data": problem["data"]})
                except Exception as exc:
                    if getattr(exc, "code", None) != "invalid_arguments":
                        raise
                    record["schema"].append("invalid_arguments")
                else:
                    record["schema"].append("ok")
                response = entries[0].handler({"data": problem["data"]})
                if variant == 0 and matches(response.get("values"), problem["expected"]):
                    record["public_values"] = response["values"]
                record["cases"].append(response.get("ok") is True and matches(
                    response.get("values"), problem["expected"]) and
                    problem["data"] == scenario(index, variant)["data"])
    finally:
        ended = trials.end(pid)
        record["clean"] = ended.ok and not registrations() and kernel.active_instance(pid) is None
    record["ok"] = (record["cases"] == [True] * 3 and record["clean"] and
                    record["manual"] and record["read_only"])
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folders", nargs="+", type=Path)
    parser.add_argument("--review", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    review = json.loads(args.review.read_text(encoding="utf-8-sig"))
    os.environ["BANDSCOPE_SMOKE"] = "1"
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.contracts.plugin import BandScopePlugin
    from bandscope.kernel.lifecycle import KernelRuntime

    class Client(BandScopePlugin):
        def activate(self, ctx):
            self.ctx = ctx

    app = QApplication.instance() or QApplication([])
    records = {}
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        kernel = KernelRuntime(data_root=root / "host", load_external_plugins=False)
        try:
            boot = kernel.boot()
            if not boot.ok or not boot.healthy:
                raise RuntimeError("Unhealthy trial kernel")
            client = Client()
            kernel.activate_plugin_object(client, plugin_id="stress_client", version="1.0.0")
            for label in sorted(review):
                try:
                    index = int(label[1:])
                    if label != f"P{index:02}" or index not in range(1, 11):
                        raise ValueError("Unexpected task")
                    source, = [f / label for f in args.folders if (f / label).is_dir()]
                    dest = root / ("stress_" + label.lower())
                    stage_reviewed(source, dest, review[label])
                    records[label] = exercise(kernel, client.ctx, dest, index)
                except Exception as exc:
                    records[label] = {"error": type(exc).__name__, "message": str(exc)[:140]}
                app.processEvents()
                print(label, records[label])
        finally:
            kernel.shutdown()
            app.processEvents()
    args.out.write_text(json.dumps(records, indent=2), encoding="utf8")
    return int(not records or not all(r.get("ok") for r in records.values()))


if __name__ == "__main__":
    raise SystemExit(main())
