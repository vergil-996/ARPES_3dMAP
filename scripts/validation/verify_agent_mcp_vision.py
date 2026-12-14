"""Synthetic SDK client → approved PNG → model → grid check. Never accepts a data path."""
import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time


async def sdk_client():
    """Only this subprocess needs the external MCP SDK. It never receives a provider key."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    config = json.loads(sys.stdin.readline())
    async with stdio_client(StdioServerParameters(**config)) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()

            async def call(name, params):
                result = await client.call_tool(name, params)
                if result.isError:
                    raise RuntimeError(name)
                return json.loads(result.content[0].text), result.content[1:]

            workspace, _ = await call("get_workspace", {})
            source, = workspace["sources"]
            page, = source["pages"]
            target = dict(source_id=source["source_id"], page_id=page["page_id"])
            info, _ = await call("describe_page", target)
            target["revision"] = info["revision"]
            chart, blocks = await call("observe_plot", dict(target, plane="xy", indices=[4]))
            image, = blocks
            assert image.type == "image" and image.mimeType == "image/png"
            # The model relay checks exact bytes against the host's approval before transmission.
            print(image.data, flush=True)
            point = json.loads(sys.stdin.readline())
            if not point:
                return
            mark = dict(target, image_id=chart["image_id"], region=point)
            checked, _ = await call("observe_plot", mark)
            sample, _ = await call("measure", dict(mark, operation="stats"))
            region = checked["region"]
            assert checked["panels"][0]["indices"] == [4, 4]
            assert sample["measured"]["indices"]["E"] == [4, 4]
            assert region["total"] == sample["measured"]["total"]
            print(json.dumps(region["indices"]), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mcp-python", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--saved-active", action="store_true")
    args = parser.parse_args()
    settings = None
    if args.live:
        from scripts.validation.verify_agent_recovery import credentials
        settings = credentials(args.saved_active)
    elif args.saved_active:
        parser.error("--saved-active requires --live")

    import tests  # isolate the synthetic window before creating Qt objects
    from PyQt5.QtWidgets import QApplication
    from bandscope.app.agent_operations import AgentSession
    from bandscope.app.mcp_bridge import WindowBridge
    from tests.support.agent_vision import write_pocket_source
    from tests.support.view_recipe import control_window
    from scripts.validation.verify_agent_vision import locate

    app = QApplication.instance() or QApplication([])
    approved = []

    def approve(png, _page):
        approved.append(png)
        return True

    with tempfile.TemporaryDirectory() as folder, ThreadPoolExecutor(max_workers=1) as worker:
        path = Path(folder) / "sample.npz"
        truth = write_pocket_source(path, seed=42)
        window = control_window()
        process = bridge = None
        try:
            assert window.load_data(str(path))
            window.core.source_identity.future.result(timeout=20)
            sid = window.source_manager.active_id
            before = set(window.left_workspace.page_specs)
            bridge = WindowBridge(window, lambda _: AgentSession(window, [sid], approve_image=approve),
                                  lambda *_: None)
            config = dict(command=sys.executable, args=[
                str(Path(__file__).resolve().parents[2] / "start.py"), "--agent-mcp", bridge.open()])
            process = subprocess.Popen([str(args.mcp_python.resolve()), "-I", __file__, "--client"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

            def send(item):
                process.stdin.write(json.dumps(item) + "\n")
                process.stdin.flush()

            def receive():
                line = worker.submit(process.stdout.readline, 3 * 1024**2)
                deadline = time.monotonic() + 45
                while not line.done():
                    if time.monotonic() > deadline:
                        raise TimeoutError("SDK timeout")
                    app.processEvents()
                    time.sleep(.01)
                return line.result().strip()

            send(config)
            png = base64.b64decode(receive(), validate=True)
            if not png or approved != [png]:
                raise RuntimeError("Unapproved image")
            point, tokens = locate(settings, png, "high") if settings else ([.5, .5], 0)
            send(point)
            bounds = json.loads(receive()) if point else None
            if process.wait(timeout=15) != 0:
                raise RuntimeError("SDK failed")
            inside = bool(bounds and truth[tuple(pair[0] for pair in bounds)])
            assert set(window.left_workspace.page_specs) == before
            print(json.dumps(dict(live=args.live, identical_png=True, checked=bool(bounds),
                                  inside_ring=inside, tokens=tokens)))
            return 0 if bounds and inside == args.live else 1
        finally:
            if bridge:
                bridge.stop()
            if process:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=10)
                process.stdin.close()
                process.stdout.close()
            window.close()
            app.processEvents()


if __name__ == "__main__":
    if sys.argv[1:] == ["--client"]:
        asyncio.run(sdk_client())
    else:
        raise SystemExit(main())
