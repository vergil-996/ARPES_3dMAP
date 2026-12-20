"""MCP tools protocol. A connection gets no tools until the user pairs it."""
import base64
import json
import uuid

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")


class Protocol:
    def __init__(self, pair, report):
        self.pair = pair
        self.report = report
        self.session = None
        self.ready = False
        self.client = ""

    def receive(self, message):
        if not isinstance(message, dict):
            message = {}
        base = {"jsonrpc": "2.0", "id": message.get("id")}

        def error(code, text):
            return dict(base, error={"code": code, "message": text})

        method = message.get("method")
        params = message.get("params", {})
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return error(-32600, "Invalid request")
        if "id" not in message:
            if self.session and method == "notifications/initialized":
                self.ready = True
            return None
        if not isinstance(params, dict):
            return error(-32602, "Invalid parameters")
        if method == "initialize" and self.session is None:
            info = params.get("clientInfo")
            if not isinstance(info, dict):
                return error(-32602, "Missing clientInfo")
            self.client = str(info.get("name", "MCP"))[:80]
            self.session = self.pair(self.client)
            if not self.session:
                return error(-32001, "Pairing declined")
            requested = params.get("protocolVersion")
            result = {"protocolVersion": requested if requested in VERSIONS else VERSIONS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "bandscope", "version": "1.0"}}
        elif method == "ping":
            result = {}
        elif not self.ready or not self.session.active:
            return error(-32002, "Not paired")
        elif method == "tools/list":
            result = {"tools": [{"name": key, "description": t.description, "inputSchema": t.schema()}
                                for key, t in self.session.available().items()]}
        elif method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str) or name not in self.session.available():
                return error(-32602, "Unknown tool")
            args = params.get("arguments", {})
            data = self.session.call(name, args)
            self.report(name, args if data["ok"] else {}, data)
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                      "isError": not data["ok"]}
            if name in ("observe_plot", "preview") and data.get("image_id"):
                image = self.session.take_image(data["image_id"])
                if not image:
                    result.update(isError=True, content=[{"type": "text", "text": "image_unavailable"}])
                    return dict(base, result=result)
                result["content"].append({"type": "image", "mimeType": "image/png",
                                          "data": base64.b64encode(image).decode("ascii")})
            if not data["ok"] and data.get("error_code") == "invalid_arguments":
                response = error(-32602, "Invalid tool arguments")
                response["error"]["data"] = data
                return response
        else:
            return error(-32601, "Method not found")
        return dict(base, result=result)


class McpSession:
    """Session adapter handed to mcp.Protocol for one explicitly enabled local client."""

    def __init__(self, runtime, client="MCP"):
        self.runtime = runtime
        self.client = str(client or "MCP")
        self.connection_id = "mcp:" + uuid.uuid4().hex[:12]
        self.active = True
        self.session_id = getattr(runtime, "active_session_id", None)
        self.history = {}
        self.mode = "analysis"
        self.directory = ""
        try:
            self.sources = [str(item.source_id) for item in (runtime.workspace.list_sources() or ())]
        except Exception:
            self.sources = []

    def available(self):
        if hasattr(self.runtime, "mcp_tools"):
            return dict(self.runtime.mcp_tools())
        return {name: entry["tool"] for name, entry in self.runtime.catalog().items()
                if name not in ("search_project_files", "edit_project_file")}

    def call(self, name, args):
        if not self.active or not isinstance(args, dict):
            return {"ok": False, "error_code": "invalid_arguments", "executed": False}
        if name in ("search_project_files", "edit_project_file", "check_requirements"):
            return {"ok": False, "error_code": "not_authorized", "reason": "caller_not_allowed", "executed": False}
        if name == "read_project_file" and ("start_line" in args or "end_line" in args):
            return {"ok": False, "error_code": "invalid_arguments", "reason": "unexpected_field",
                    "field": "arguments", "executed": False}
        if name == "observe_plot" or (name == "preview" and args.get("image")):
            confirm = getattr(self.runtime, "confirm_mcp_image", None)
            if not confirm or not confirm(f"允许向 MCP 客户端 {self.client} 发送本次图像？"):
                return {"ok": False, "error_code": "image_declined"}
        if not self.active:
            return {"ok": False, "error_code": "revoked"}
        result = self.runtime.execute_tool(
            name, args, session_id=self.session_id, caller="mcp", caller_id=self.connection_id
        )
        if "error_code" not in result and not result.get("ok"):
            result["error_code"] = "action_failed"
        return result

    def take_image(self, image_id):
        if not self.active:
            return None
        try:
            return self.runtime.take_image(
                image_id, caller_id=self.connection_id, session_id=self.session_id
            )
        except TypeError:
            return self.runtime.take_image(image_id)

    def lock_to_analysis(self):
        self.mode = "analysis"
        return None

    def revoke(self):
        self.active = False

    def on_reported(self, name, args, data, client=""):
        return None

