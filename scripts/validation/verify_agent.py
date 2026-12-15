# 已下线（2026-12-15）：本脚本依赖旧 AgentDialog 内部结构（turn / _request / _card / _pending 等），
# 这些入口已随双模式改造移除，直接运行会失败。对应验收由 scripts/validation/verify_agent_dual_mode.py 覆盖。
# 保留仅供历史参考，不再维护。
"""Opt-in synthetic-only smoke test. No user data, credentials or transcripts on disk."""
import argparse
import asyncio
import getpass
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path


async def _client():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = json.loads(sys.stdin.readline())
    async with stdio_client(StdioServerParameters(**config)) as (reader, writer):
        async with ClientSession(reader, writer) as channel:
            await channel.initialize()
            assert {"manage_view", "create_result", "inspect_controls", "operate_control",
                    "run_selection_edc", "export_1d"} <= {t.name for t in (await channel.list_tools()).tools}

            async def call(name, **params):
                reply = await channel.call_tool(name, params)
                assert not reply.isError, reply.content[0].text
                return json.loads(reply.content[0].text)

            source = (await call("get_workspace"))["sources"][0]
            target = dict(source_id=source["source_id"], page_id=source["pages"][0]["page_id"])
            page = await call("describe_page", **target)
            args = dict(**target, revision=page["revision"], register=True, request_id="create")
            edc = await call("run_selection_edc", **args)
            assert len(edc["curves"]) == 2
            assert await call("run_selection_edc", **args) == edc
            target["page_id"] = edc["result_page_id"]
            result = await call("describe_page", **target)
            for fmt, kind in [("csv", "data"), ("pdf", "figure")]:
                await call("export_1d", **target, revision=result["revision"], request_id=fmt,
                           fmt=fmt, kind=kind, filename="sample."+fmt)
            source = next(s for s in (await call("get_workspace"))["sources"] if s["active"])
            target = dict(source_id=source["source_id"],
                          page_id=next(p["page_id"] for p in source["pages"] if p["focused"]))
            copy = await call("manage_view", **target, action="new", request_id="another")
            assert copy["view_count"] == 2 and copy["page_id"] != target["page_id"]
            target["page_id"] = copy["page_id"]
            controls = await call("inspect_controls", **target)
            assert "inferno" in controls["controls"]["colormap"]["choices"]
            changed = await call("operate_control", **target, control_id="colormap",
                                 value="inferno", request_id="color")
            assert changed["value"] == "inferno"
            closed = await call("manage_view", **target, action="close", request_id="close")
            assert closed["view_count"] == 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--live", action="store_true")
    group.add_argument("--live-views", action="store_true")
    group.add_argument("--mcp-python", type=Path)
    parser.add_argument("--bridge-exe", type=Path)
    args = parser.parse_args()
    key = getpass.getpass("DeepSeek key (session only): ") if args.live or args.live_views else ""
    import tests  # isolated settings, before QApplication
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from tests.support.agent import MemoryStore, isolated_agent
    from tests.support.view_recipe import control_window, synthetic_npz
    from bandscope.agent.credentials import Provider, ProviderStore
    from bandscope.agent.deepseek import ENDPOINT, MODEL
    from bandscope.core.crop_model import CropSelection
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        window = control_window()
        process = None
        try:
            for i in (1, 2):
                path = root / f"sample{i}.npz"
                synthetic_npz(path, seed=i)
                assert window.load_data(str(path))
                window.core.source_identity.future.result(timeout=30)
                if i == 1:
                    first = window.source_manager.active_id
                    pid = window.left_workspace.current_page_id
                    for x in [-1., .5]:
                        box = CropSelection("3d", ("X", "Y", "E"), (x, x+.5, -2., 2., -1., 1.))
                        window.selection_controller.page_selections.add(pid, box)
            focus = window.left_workspace.current_page_id
            # Validation must never read or overwrite a user's saved provider.
            store = MemoryStore()
            config = isolated_agent(window, tmp, store=store)
            window.open_agent()
            panel = window.agent_dialog
            if key:
                store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, key))
                config.reload()
            panel.sources.add(first)
            panel.mode.setCurrentIndex(2)
            panel._set_folder(tmp)
            records = []
            report = panel._report

            def capture(name, params, result, origin="agent"):
                records.append((name, result.get("error_code", "ok")))
                print(records[-1], flush=True)
                report(name, params, result, origin)
            panel._report = capture
            if args.live or args.live_views:
                panel.prompt.setPlainText(
                    "给当前页新建一个独立视图，原视图保留。只把新视图色带调成 inferno，核对后简短报告。"
                    if args.live_views else
                    "先列出工作区。使用第一个数据源主页两个选区，创建一张EDC结果页，"
                    "将结果以 sample.csv 和 sample.pdf 导出到已授权目录。保持当前焦点，简短报告结果。")
                panel.start()
            else:
                panel._confirm = lambda text: True
                panel._enable()
                config = json.loads(panel.external_state()[1])["mcpServers"]["bandscope"]
                if args.bridge_exe:
                    config["command"] = str(args.bridge_exe.resolve())
                    config["args"] = config["args"][-2:]
                process = subprocess.Popen([str(args.mcp_python), __file__, "--client"],
                                           stdin=subprocess.PIPE, text=True)
                process.stdin.write(json.dumps(config)+"\n")
                process.stdin.close()

            deadline = time.monotonic() + 310
            while (process.poll() is None if process else panel.turn is not None):
                if time.monotonic() > deadline:
                    raise TimeoutError()
                app.processEvents()
                time.sleep(.01)
            assert not process or process.returncode == 0
            if args.live or args.live_views:
                assert panel.current.messages and panel.current.messages[-1]["role"] == "assistant"
            if args.live_views:
                ws = window.left_workspace
                assert len(ws.view_order) == 2 and ws.current_page_id != focus
                assert ws.view_for_page(focus)
                assert window.page_render.colormap_selector.current_colormap() == "inferno"
                ws.activate_page(focus)
                assert window.page_render.colormap_selector.current_colormap() != "inferno"
                print("OK: two views, independent colormaps")
                return
            assert (root/"sample.csv").stat().st_size > 50
            assert (root/"sample.pdf").read_bytes().startswith(b"%PDF")
            assert window.left_workspace.current_page_id == focus
            assert len(window.source_manager.get(first).page_ids) == 2
            print("OK: two boxes, one background result, CSV, PDF, focus unchanged")
        finally:
            if process and process.poll() is None:
                process.kill()
                process.wait()
            window.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["--client"]:
        asyncio.run(_client())
    else:
        main()
