"""5C discovery replay. Run as a module for one JSON record per offline trace.

The transport supplies a fixed tool choice each round. KernelRuntime and AgentRuntime
apply the actual scope policy, select the projection and execute admitted calls.
Byte counts describe this synthetic workload, not token use or model accuracy.
"""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from bandscope.builtin.agent import prompts
from bandscope.builtin.agent.deepseek import Settings, Turn, prepare_transport_body
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.service import AgentService
from bandscope.builtin.agent.tools import chat_toolset
from bandscope.contracts.agent import AgentToolContribution, AuthorizationLevel
from bandscope.contracts.plugin import BandScopePlugin, PluginContributions, PluginManifestV2
from bandscope.contracts.services import CORE_AGENT, EXT_AGENT_TOOLS
from bandscope.kernel.lifecycle import KernelRuntime


LIST = "list_plugin_actions"
DETAIL = "describe_plugin_action"
RUN = "run_plugin_action"
TARGET = "lab:fwhm"
HIDDEN = ("lab:manual", "lab:undeclared")
QUESTION = "求这条谱线的半峰全宽，单位 meV。"
SUMMARY_FIELDS = ("tool_id", "title", "description_plain", "applicable_page_kinds", "op_class")
PARAMS = {"source_id": "s", "spacing_mev": 2}


def _bytes(value):
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))


def _action(tool_id, generation, executions):
    """One isolated trace with a known half-height crossing on either side."""
    def measure(params):
        executions.append((tool_id, generation, dict(params)))
        counts = (0, 2, 4, 2, 0)
        half = max(counts) / 2
        indices = [i for i, value in enumerate(counts) if value >= half]
        width = (indices[-1] - indices[0]) * params["spacing_mev"]
        return {"ok": True, "generation": generation, "source_id": params["source_id"],
                "value": width if tool_id == TARGET else width / 2, "unit": "meV"}

    full = tool_id == TARGET
    return AgentToolContribution(
        tool_id=tool_id, title="半高全宽" if full else "半高半宽 " + tool_id,
        description_plain="返回左右半高点间距。" if full else "返回半峰宽度的一半。",
        handler=measure, applicable_page_kinds=None,
        parameters_schema={
            "type": "object",
            "properties": {
                "source_id": {"type": "string", "description": "当前谱线的数据源"},
                "spacing_mev": {"type": "number", "minimum": 0.1, "description": "采样间距"},
            },
            "required": ["source_id", "spacing_mev"],
        },
        unit_constraints={"spacing_mev": "meV"},
        examples=("全峰宽度 FWHM" if full else "计算谱峰 HWHM",),
    )


class _AgentHost(BandScopePlugin):
    """Keep the real agent service and kernel policy, without unrelated bundled actions."""

    def activate(self, ctx):
        workspace = SimpleNamespace(list_sources=lambda: [SimpleNamespace(source_id="s")])
        self.runtime = AgentRuntime(ctx, workspace=workspace, confirm_callback=lambda _: False)
        ctx.register_service(CORE_AGENT, AgentService(self.runtime), version="2.0")

    def deactivate(self):
        self.runtime.close()


class _Lab(BandScopePlugin):
    def __init__(self, ids, generation, executions):
        self.actions = [_action(key, generation, executions) for key in ids]

    def activate(self, ctx):
        for action in self.actions:
            ctx.contribute(EXT_AGENT_TOOLS, action)


@contextmanager
def _fixture(size, question=QUESTION, *, include_hidden=False):
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
        kernel = KernelRuntime(data_root=Path(tmp), load_external_plugins=False)
        cleanup.callback(kernel.shutdown)
        kernel._register_kernel_services()
        host = _AgentHost()
        kernel.activate_plugin_object(host, plugin_id="builtin.agent")
        runtime = host.runtime
        runtime.set_authorization_level(AuthorizationLevel.AUTO)
        runtime.toggle_source(None, "s", True)
        # The expected IDs come from the fixture, never from the filtered catalog.
        ids = [f"lab:half_{i:02d}" for i in range(size - 1)] + [TARGET]
        scopes = dict.fromkeys(ids, "internal")
        declared = tuple(ids)
        if include_hidden:
            declared += HIDDEN
            scopes[HIDDEN[0]] = "manual"  # HIDDEN[1] exercises the version-1 default.
        manifest = PluginManifestV2(
            id="lab", name="Lab", version="1.0.0", entry_point="entry:Plugin",
            requires_app=">=2.3.0,<3.0.0", contributes=PluginContributions(agent_tools=declared),
            action_access_version=1, action_access=scopes,
        )
        replay = _Replay(kernel, runtime, ids, question)
        kernel.activate_plugin_object(_Lab(declared, 1, replay.executions), plugin_id="lab",
                                      version=manifest.version, manifest=manifest)
        yield replay


class _Replay:
    def __init__(self, kernel, runtime, ids, question):
        self.kernel = kernel
        self.runtime = runtime
        self.initial_size = len(ids)
        self.expected_ids = ids
        self.executions = []
        tools = chat_toolset("analysis", vision=False)
        instruction = prompts.compose("analysis", tool_names=tools, vision=False)
        settings = Settings("", "http://localhost", "offline")
        self.turn = Turn(settings, tools, question, instruction=instruction, steps=8, context=128_000)
        self.requests = []
        self.initial_request_sha256 = None
        self.responses = []
        self.calls = []
        self.tool_request_bytes = []
        self.receipt_bytes = []
        self.errors = []
        self.omitted = []
        self.first_valid = None
        self.action = None

    def _reply(self, message):
        def transport(settings, payload, timeout, on_delta):
            # Match deepseek.stream's wire serialization, including repeated history.
            body = prepare_transport_body(settings, payload)
            if not self.requests:
                canonical = json.dumps(body, sort_keys=True, allow_nan=False).encode("utf-8")
                self.initial_request_sha256 = hashlib.sha256(canonical).hexdigest()
            self.requests.append(len(json.dumps(body, allow_nan=False).encode("utf-8")))
            reason = "tool_calls" if "tool_calls" in message else "stop"
            response = {"choices": [{"message": message, "finish_reason": reason}]}
            self.responses.append(_bytes(response))
            return response

        return self.turn.receive(self.turn.request(transport=transport))

    def call(self, name, args):
        """Turn.execute_next's session adapter. Only admitted calls reach the runtime."""
        self.calls.append(name)
        self.tool_request_bytes.append(_bytes({"name": name, "arguments": args}))
        return self.runtime.execute_tool(name, args)

    def query(self, name, **args):
        function = {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}
        call_id = f"call-{len(self.requests) + 1}"
        self._reply({"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": function}
        ]})
        self.turn.execute_next(self)
        # Read what was actually settled into the tool message, not a predicted receipt.
        content = self.turn.messages[-1]["content"]
        self.receipt_bytes.append(len(content.encode("utf-8")))
        result = json.loads(content)
        if not result["ok"]:
            self.errors.append(result["error_code"])
        elif name == LIST:
            visible = {item["tool_id"] for item in result["tools"]}
            self.omitted.extend(sorted(set(self.expected_ids) - visible))
        elif name == RUN:
            self.action = result
            if self.first_valid is None and self.executions[-1][0] == TARGET:
                self.first_valid = len(self.requests)
        return result

    def run(self, tool_id, **changes):
        return self.query(RUN, tool_id=tool_id, request_id=f"r-{len(self.requests) + 1}",
                          params={**PARAMS, **changes})

    def finish(self, path, **metrics):
        self._reply({"role": "assistant", "content": "回放结束。"})
        # Receipts are already present in subsequent requests. Do not count them twice.
        report = {
            "size": self.initial_size, "final_size": len(self.expected_ids), "path": path,
            "initial_request_sha256": self.initial_request_sha256,
            "request_bytes": sum(self.requests), "scripted_response_bytes": sum(self.responses),
            "exchange_bytes": sum(self.requests) + sum(self.responses),
            "request_bytes_by_round": self.requests, "tool_request_bytes": sum(self.tool_request_bytes),
            "tool_exchange_bytes": sum(self.tool_request_bytes) + sum(self.receipt_bytes),
            "receipt_bytes": sum(self.receipt_bytes), "receipt_bytes_by_call": self.receipt_bytes,
            "rounds": len(self.requests), "first_valid_round": self.first_valid,
            "tool_calls": len(self.calls), "calls": self.calls, "executions": self.executions,
            "omitted_ids": self.omitted if LIST in self.calls else None,
            "errors": self.errors, "artifact": self.action,
            **metrics,
        }
        if __name__ == "__main__":
            print(json.dumps(report, ensure_ascii=False))
        return report


class CatalogReplayTests(unittest.TestCase):
    def test_contract_symbols_focus_on_definitions_across_both_tool_names(self):
        with _fixture(2) as replay:
            call = replay.runtime.execute_tool
            by_name = call("inspect_plugin_contracts", {"topic": "AgentToolContribution"})
            self.assertTrue(by_name["ok"], by_name)
            text = by_name["text"]
            self.assertIn("contracts/agent.py", text)
            self.assertIn("class AgentToolContribution", text)
            self.assertIn("必须且只能提供", text)
            self.assertIn("handler:", text)
            self.assertIn("command_id:", text)
            self.assertIn("parameters_schema:", text)
            self.assertNotIn("SelfTestReport", text)
            self.assertNotIn("contracts/services.py", text)
            for query in ("bandscope.contracts.agent.AgentToolContribution", "AgentToolContribution handler",
                          "AgentToolContribution to_dict", "AgentToolContribution.command_id",
                          "agent.AgentToolContribution", "agenttoolcontribution"):
                with self.subTest(query=query):
                    self.assertEqual(call("query_plugin_api", {"query": query}), by_name)
            module = call("query_plugin_api", {"section": "agent"})["text"]
            self.assertIn("class SelfTestReport", module)
            self.assertLess(len(text.encode()), len(module.encode()))

    def test_contract_members_and_topics_have_separate_fallbacks(self):
        from bandscope.builtin.agent.contracts_introspection import inspect_plugin_contracts, lookup_contracts

        method = inspect_plugin_contracts("PluginContext.contribute")
        self.assertIn("class PluginContext", method)
        self.assertIn("def contribute(self, extension_point:", method)
        self.assertNotIn("register_service", method)
        self.assertNotIn("class BandScopePlugin", method)
        self.assertFalse(lookup_contracts("PluginContext.missing_method")["matched"])
        point = inspect_plugin_contracts("EXT_AGENT_TOOLS")
        self.assertIn("agent.tools", point)
        self.assertNotIn("class IWorkspaceService", point)
        self.assertIn("兼容", inspect_plugin_contracts("MAX_VIEWS"))
        self.assertIn("def authorization_decision(", inspect_plugin_contracts("authorization_decision"))
        symbols = inspect_plugin_contracts("AgentToolContribution, AuthorizationClass")
        self.assertIn("class AgentToolContribution", symbols)
        self.assertIn("READ = 'read'", symbols)
        self.assertNotIn("class TestHarnessDriver", symbols)
        self.assertIn("ctx.extensions.register", inspect_plugin_contracts("ext.denoise_methods"))
        self.assertIn("class TestHarnessDriver", inspect_plugin_contracts("all"))
        self.assertEqual(inspect_plugin_contracts("overview"), inspect_plugin_contracts(""))
        self.assertFalse(lookup_contracts("missing.AgentToolContribution")["matched"])
        self.assertFalse(lookup_contracts("absent_fragment_xyz")["matched"])

    def test_symbol_lookup_reads_current_contract_without_importing_it(self):
        from unittest.mock import patch
        from bandscope.builtin.agent import contracts_introspection as contracts

        with tempfile.TemporaryDirectory() as tmp, patch.object(contracts, "CONTRACTS_DIR", Path(tmp)):
            path = Path(tmp) / "probe.py"
            for default in (1, 2):
                path.write_text(f"raise RuntimeError()\nclass Probe:\n    value: int = {default}\n"
                                "class Referent:\n    data: Probe\n", encoding="utf-8")
                self.assertIn("class Referent", contracts.inspect_plugin_contracts("probe"))
                text = contracts.inspect_plugin_contracts("probe.Probe")
                self.assertIn(f"value: int = {default}", text)
                self.assertNotIn("class Referent", text)

    def test_view_guidance_keeps_compatibility_value_out_of_capacity_decisions(self):
        from bandscope.builtin.agent import contracts_introspection, intent
        from bandscope.builtin.agent.dialog import _HINTS
        from bandscope.contracts.services import MAX_VIEWS

        overview = contracts_introspection.inspect_plugin_contracts("")
        examples = contracts_introspection.inspect_plugin_contracts("examples")
        tools = chat_toolset("analysis", vision=False)
        prompt = prompts.compose("analysis", tool_names=tools, vision=False)
        self.assertRegex(overview, rf"MAX_VIEWS={MAX_VIEWS}[^\n]*兼容")
        for text in (examples, intent.BLANK_VIEW_MESSAGE, tools["manage_view"].description, prompt):
            self.assertIn("按需", text)
        for text in (intent.BLANK_VIEW_NEXT_ACTION, _HINTS["view_limit"], overview, examples,
                     contracts_introspection.inspect_plugin_contracts("services"), prompt,
                     tools["manage_view"].description):
            self.assertNotRegex(text, r"(?:满|最多|上限|已打开)\s*[六6]\s*(?:格|个视图)")
        for key in ("page_registered", "view_opened", "focused", "page_id", "revision", "并行"):
            self.assertIn(key, prompt)
        self.assertIn("授权", _HINTS["not_authorized"])
        self.assertIn("资源", _HINTS["view_limit"])
        self.assertNotEqual(_HINTS["view_not_open"], _HINTS["not_authorized"])
        self.assertIn("视图", _HINTS["view_not_found"])
        self.assertIn("page_registered", tools["create_result"].description)
        self.assertIn("page_id", tools["describe_page"].description)

    def test_bundled_projection_agrees_with_declarations(self):
        # Separate from the fixed-size benchmark. The actual catalog may grow.
        from tests.plugins._official_support import ensure_app, prepare_data_root, process_events

        app = ensure_app()
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            kernel = KernelRuntime(data_root=prepare_data_root(Path(tmp)), load_external_plugins=False)
            cleanup.callback(process_events, app)
            cleanup.callback(kernel.shutdown)
            # Optional UI dependencies can print startup notices. Keep JSONL clean.
            with redirect_stdout(sys.stderr):
                boot = kernel.boot()
            self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
            runtime = kernel.active_instance("builtin.agent").plugin.runtime
            runtime.set_authorization_level(AuthorizationLevel.AUTO)
            expected = []
            for instance in kernel.active_instances():
                manifest = instance.manifest
                for key in manifest.contributes.agent_tools:
                    if not manifest.action_access_version or manifest.action_access.get(key) in ("internal", "external"):
                        expected.append(key)
            target = "builtin.crop_selection:add_selection"
            self.assertIn(target, expected)
            question = "查看框选动作需要哪些参数。"
            full = _Replay(kernel, runtime, expected, question)
            rows = full.query(LIST)["tools"]
            self.assertCountEqual([row["tool_id"] for row in rows], expected)
            descriptions = {row["tool_id"]: row["description_plain"] for row in rows}
            self.assertIn("按需", descriptions["builtin.agent:open_blank_view"])
            self.assertIn("view_opened", descriptions["builtin.agent:copy_view"])
            self.assertNotIn("满 6 格", descriptions["builtin.agent:open_blank_view"])
            original = next(row for row in rows if row["tool_id"] == target)
            self.assertTrue(original["parameters_schema"]["properties"])
            baseline = full.finish("bundled_full")
            compact = _Replay(kernel, runtime, expected, question)
            summary = compact.query(LIST, summary=True)["tools"]
            self.assertEqual(summary, [{key: row[key] for key in SUMMARY_FIELDS} for row in rows])
            self.assertEqual(compact.query(DETAIL, tool_id=target)["tool"], original)
            expanded = compact.finish("bundled_summary")
            self.assertEqual(expanded["initial_request_sha256"], baseline["initial_request_sha256"])
            self.assertEqual(expanded["omitted_ids"], [])

    def _discover(self, replay, path):
        if path == "direct":
            return TARGET
        if path == "known_id":
            item = replay.query(DETAIL, tool_id=TARGET)["tool"]
        else:
            listing = replay.query(LIST, summary=True) if path == "summary" else replay.query(LIST)
            rows = listing["tools"]
            self.assertEqual(listing["count"], len(replay.expected_ids))
            self.assertCountEqual([row["tool_id"] for row in rows], replay.expected_ids)
            # A scripted synonym, not a claim about automatic semantic search.
            matches = [row for row in rows if row["title"].replace("半高", "半峰") in QUESTION]
            self.assertEqual(len(matches), 1)
            item = matches[0]
            if path == "summary":
                for row in rows:
                    self.assertCountEqual(row, SUMMARY_FIELDS)
                item = replay.query(DETAIL, tool_id=item["tool_id"])["tool"]
        self.assertCountEqual(item["parameters_schema"]["required"], PARAMS)
        self.assertEqual(item["unit_constraints"]["spacing_mev"], "meV")
        return item["tool_id"]

    def test_discovery_cost_and_parameter_recovery(self):
        prefixes = {"direct": [], "known_id": [DETAIL], "full": [LIST], "summary": [LIST, DETAIL]}
        initial_requests = set()
        for size in (1, 3, 53):
            for repair in (False, True):
                costs = {}
                for path, prefix in prefixes.items():
                    with self.subTest(size=size, path=path, repair=repair), _fixture(size) as replay:
                        tool_id = self._discover(replay, path)
                        if repair:
                            invalid = replay.run(tool_id, spacing_mev=0)
                            self.assertFalse(invalid["ok"])
                            self.assertFalse(invalid["executed"])
                            self.assertEqual(invalid["field"], "spacing_mev")
                            self.assertTrue(invalid["next_action"])
                            self.assertEqual(replay.executions, [])
                        replay.run(tool_id)
                        row = replay.finish(path + ("_repair" if repair else ""))
                        initial_requests.add(row["initial_request_sha256"])
                        self.assertEqual(row["calls"], prefix + [RUN] * (1 + repair))
                        self.assertEqual(row["tool_calls"], len(prefix) + 1 + repair)
                        self.assertEqual(row["first_valid_round"], row["tool_calls"])
                        self.assertEqual(row["rounds"], row["tool_calls"] + 1)
                        self.assertEqual(row["errors"], ["invalid_arguments"] if repair else [])
                        self.assertEqual(row["omitted_ids"], [] if LIST in prefix else None)
                        self.assertEqual(row["executions"], [(TARGET, 1, PARAMS)])
                        artifact = row["artifact"]
                        self.assertTrue(artifact["ok"])
                        self.assertEqual((artifact["source_id"], artifact["generation"]), ("s", 1))
                        self.assertEqual((artifact["value"], artifact["unit"]), (4, "meV"))
                        costs[path] = row
                if len(costs) == len(prefixes):
                    self.assertLess(costs["direct"]["request_bytes"], costs["known_id"]["request_bytes"])
                    if size == 1:
                        self.assertGreater(costs["summary"]["receipt_bytes"], costs["full"]["receipt_bytes"])
                    if size == 53:
                        self.assertLess(costs["summary"]["receipt_bytes"], costs["full"]["receipt_bytes"])
        self.assertEqual(len(initial_requests), 1, "All comparisons need the same first request")

    def test_example_only_match_needs_full_fallback(self):
        term = "全峰宽度"
        with _fixture(53, f"求这条谱线的{term}，单位 meV。") as replay:
            summary = replay.query(LIST, summary=True)["tools"]
            summary_hits = [row["tool_id"] for row in summary if term in json.dumps(row, ensure_ascii=False)]
            self.assertEqual(summary_hits, [])
            full = replay.query(LIST)["tools"]
            hits = [row["tool_id"] for row in full if term in json.dumps(row, ensure_ascii=False)]
            self.assertEqual(hits, [TARGET])
            self.assertTrue(replay.run(hits[0])["ok"])
            report = replay.finish("summary_fallback", summary_matches=summary_hits, full_matches=hits)
            self.assertEqual(report["omitted_ids"], [])
            self.assertEqual(report["first_valid_round"], 3)

    def test_unknown_id_never_runs_a_similar_action(self):
        with _fixture(3) as replay:
            typo = "lab:fwhn"
            self.assertEqual(replay.query(DETAIL, tool_id=typo)["error_code"], "not_found")
            self.assertEqual(replay.run(typo)["error_code"], "not_found")
            report = replay.finish("unknown")
            self.assertEqual(report["executions"], [])
            self.assertIsNone(report["artifact"])

    def test_stale_id_then_same_name_new_instance(self):
        with _fixture(3) as replay:
            item = replay.query(DETAIL, tool_id=TARGET)["tool"]
            previous = replay.kernel.active_instance("lab").plugin.actions[-1]
            result = replay.kernel.reload_plugin(
                "lab", plugin=_Lab(replay.expected_ids, 2, replay.executions))
            self.assertTrue(result.ok, result.message)
            self.assertNotEqual(result.old_instance_token, result.new_instance_token)
            self.assertFalse(replay.kernel.action_access.allows(previous, "internal"))
            self.assertEqual(replay.query(DETAIL, tool_id=TARGET)["tool"], item)
            self.assertEqual(replay.run(item["tool_id"])["generation"], 2)
            self.assertTrue(replay.kernel.deactivate_plugin("lab"))
            replay.expected_ids = []
            self.assertEqual(replay.query(LIST, summary=True)["tools"], [])
            self.assertEqual(replay.run(TARGET)["error_code"], "not_found")
            self.assertEqual(replay.finish("reload")["executions"], [(TARGET, 2, PARAMS)])

    def test_manual_and_undeclared_actions_are_absent_even_with_known_ids(self):
        with _fixture(3, include_hidden=True) as replay:
            self.assertEqual(len(replay.kernel.extensions.records(EXT_AGENT_TOOLS)), 5)
            full = replay.query(LIST)["tools"]
            summary = replay.query(LIST, summary=True)["tools"]
            self.assertCountEqual([row["tool_id"] for row in full], replay.expected_ids)
            self.assertEqual(summary, [{key: row[key] for key in SUMMARY_FIELDS} for row in full])
            external = replay.runtime.catalog(channel="external")
            self.assertTrue(set(replay.expected_ids + list(HIDDEN)).isdisjoint(external))
            for key in HIDDEN:
                self.assertEqual(replay.query(DETAIL, tool_id=key)["error_code"], "not_authorized")
                self.assertEqual(replay.run(key)["error_code"], "not_authorized")
                self.assertEqual(replay.runtime.execute_tool(key, PARAMS)["error_code"], "not_authorized")
            self.assertEqual(replay.finish("scope")["executions"], [])

    def test_restricted_action_disappears_without_losing_neighbors(self):
        with _fixture(3) as replay:
            key = self._discover(replay, "summary")
            replay.kernel.action_access.restrict("lab", key, "manual")
            replay.expected_ids = ["lab:half_00", "lab:half_01"]
            for args in ({}, {"summary": True}):
                rows = replay.query(LIST, **args)["tools"]
                self.assertCountEqual([row["tool_id"] for row in rows], replay.expected_ids)
            for denied in (replay.query(DETAIL, tool_id=key), replay.run(key),
                           replay.runtime.execute_tool(key, PARAMS)):
                self.assertEqual(denied["error_code"], "not_authorized")
                self.assertFalse(denied["executed"])
            report = replay.finish("restrict")
            self.assertEqual(report["executions"], [])
            self.assertEqual(report["omitted_ids"], [])

    def test_same_id_hot_swap_during_confirmation_does_not_transfer_approval(self):
        with _fixture(3) as replay:
            key = self._discover(replay, "known_id")
            reloads = []

            def approve(_prompt):
                replacement = _Lab(replay.expected_ids, 2, replay.executions)
                reloads.append(replay.kernel.reload_plugin("lab", plugin=replacement))
                return True

            replay.runtime.set_authorization_level(AuthorizationLevel.ASK)
            replay.runtime.confirm_callback = approve
            denied = replay.run(key)
            self.assertEqual(len(reloads), 1)
            self.assertTrue(reloads[0].ok, reloads[0].message)
            self.assertEqual(denied["error_code"], "not_authorized")
            self.assertFalse(denied["executed"])
            self.assertEqual(replay.finish("reload_while_approving")["executions"], [])

    def test_revoked_source_blocks_known_id_after_discovery(self):
        with _fixture(3) as replay:
            tool_id = self._discover(replay, "summary")
            replay.runtime.toggle_source(None, "s", False)
            self.assertEqual(replay.run(tool_id)["error_code"], "not_authorized")
            report = replay.finish("revoke")
            self.assertEqual(report["executions"], [])
            self.assertIsNone(report["first_valid_round"])
            self.assertIsNone(report["artifact"])


if __name__ == "__main__":
    unittest.main()
