"""MCP tools protocol. A connection gets no tools until the user pairs it."""
import base64
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
REQUEST_META_KEY = "bandscope/request_id"
_WIRE_PREFIX = "bs_mcp__"
_SAFE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def wire_name(name: str) -> str:
    """Stable name for the 2025-11-25 tool-name alphabet, independent of list order."""
    if _SAFE_NAME.fullmatch(name) and not name.startswith(_WIRE_PREFIX):
        return name
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:88]
    return _WIRE_PREFIX + stem + "__" + hashlib.sha256(name.encode()).hexdigest()[:24]


def _tool_names(tools, version):
    if version != "2025-11-25":
        return {name: name for name in tools}
    names = {}
    for name in tools:
        # If two names ever do collide, neither is callable through the alias.
        alias = wire_name(name)
        names[alias] = name if alias not in names else None
    return {alias: name for alias, name in names.items() if name is not None}


def _description(name, tool):
    if name == "write_project_file":
        return ("仅整文件写入获准工程。修改已有文件前须在本连接用 read_project_file 取得完整内容，"
                "以完整文件 file_digest 作 baseline。内容不全请停止并重新读取。"
                "请求含 JSON 外壳和转义后须小于 256 KiB。不支持局部编辑。")
    return tool.description


def _display(value):
    """Keep client-supplied text on one line in local confirmation dialogs."""
    return "".join(c if c.isprintable() else " " for c in str(value)).replace("<", "＜").replace(">", "＞")


@dataclass(frozen=True)
class _Scope:
    session_id: str
    level: str
    sources: frozenset[str]
    pages: frozenset[str]
    project_id: str
    directory: str

    @classmethod
    def capture(cls, runtime, session):
        sources = frozenset(runtime.selected_sources(session.id))
        # Source-less pages are separate targets. Merely being open is not consent.
        page_id = (session.target or {}).get("page_id")
        page = runtime.workspace.get_page(page_id) if page_id and runtime.workspace is not None else None
        pages = frozenset([page_id]) if page is not None and not page.source_id else frozenset()
        directory = str(Path(runtime.export_dir).resolve()) if runtime.export_dir else ""
        return cls(session.id, runtime.auth.level_value(), sources, pages, session.project_id or "", directory)

    def prompt(self, client, title):
        def names(ids):
            return "、".join(map(_display, sorted(ids))) or "无"

        return (
            f"允许外部 MCP 客户端「{_display(client)}」（名称由客户端提供）连接本窗口吗？\n"
            f"会话：{_display(title)}　授权上限：{self.level}\n"
            f"数据源：{names(self.sources)}\n无源页面：{names(self.pages)}\n"
            f"工程：{_display(self.project_id) or '无'}\n导出目录：{_display(self.directory) or '无'}\n"
            "获准的工具可读取数据或执行操作，结果会发送给该客户端。每次发送图像仍需单独确认。"
        )


def approve_client(runtime, client):
    """Approve exactly the scope shown locally, including across a nested Qt event loop."""
    if runtime._closed:
        return None
    session = runtime.active_session()
    if not session.id:
        return None
    scope = _Scope.capture(runtime, session)
    generation = runtime.auth_generation, runtime.binding_generation(session.id)
    prompt = scope.prompt(client, session.title)
    confirm = runtime.confirm_mcp_pair
    try:
        if confirm is not None:
            allowed = confirm(prompt)
        else:
            # Only the host callback captured when starting the bridge may substitute.
            # A transient approval installed for a chat tool must never pair a client.
            fallback = runtime.mcp_pair_fallback
            allowed = fallback and fallback({"kind": "mcp_pair", "client": client, "message": prompt})
    except Exception:
        return None
    if (allowed is not True or runtime._closed or runtime.active_session() is not session
            or generation != (runtime.auth_generation, runtime.binding_generation(session.id))
            or scope != _Scope.capture(runtime, session)):
        return None
    return runtime.pair_mcp_session(client)


class Protocol:
    def __init__(self, pair, report):
        self.pair = pair
        self.report = report
        self.session = None
        self.ready = False
        self.client = ""
        self.version = None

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
            self.client = _display(info.get("name", "MCP"))[:80].strip() or "MCP"
            self.session = self.pair(self.client)
            if not self.session:
                return error(-32001, "Pairing declined")
            requested = params.get("protocolVersion")
            self.version = requested if requested in VERSIONS else VERSIONS[0]
            result = {"protocolVersion": self.version,
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "bandscope", "version": "1.0"},
                      "instructions": (
                          "Use request_id for writes that accept it. For direct plugin tools, use "
                          "params._meta['bandscope/request_id']. If a reply is lost, the write outcome "
                          "is unknown. Check the target before retrying, especially after reconnecting. "
                          "Refresh tools/list after a plugin or permission change. Use the original tool_id "
                          "from list_plugin_actions for run_plugin_action."
                      )}
        elif method == "ping":
            result = {}
        elif not self.ready or not self.session.active:
            return error(-32002, "Not paired")
        elif method == "tools/list":
            tools = self.session.available()
            result = {"tools": [
                {"name": alias, "description": _description(name, tools[name]), "inputSchema": tools[name].schema()}
                for alias, name in _tool_names(tools, self.version).items()
            ]}
        elif method == "tools/call":
            name = params.get("name")
            tools = self.session.available()
            if not isinstance(name, str):
                return error(-32602, "Unknown tool")
            # Legacy callers may still pass canonical IDs. The reserved alias namespace
            # never falls back to a different raw ID after a permission change.
            if self.version == "2025-11-25" and name.startswith(_WIRE_PREFIX):
                name = _tool_names(tools, self.version).get(name)
            if name not in tools:
                return error(-32602, "Unknown tool")
            args = params.get("arguments", {})
            meta = params.get("_meta", {})
            if not isinstance(meta, dict):
                return error(-32602, "Invalid tool metadata")
            if REQUEST_META_KEY in meta:
                request_id = meta[REQUEST_META_KEY]
                if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
                    return error(-32602, "Invalid operation ID")
                if (isinstance(args, dict) and name == "run_plugin_action"
                        and args.get("request_id") != request_id):
                    return error(-32602, "Conflicting operation IDs")
                data = self.session.call(name, args, request_id=request_id)
            else:
                data = self.session.call(name, args)
            if not self.session.active:
                return error(-32002, "Connection revoked. Check the target before retrying.")
            image = None
            if data["ok"] and (name == "observe_plot" or (name == "preview" and args.get("image"))):
                image = self.session.take_image(data.get("image_id"))
                if not image:
                    data = {"ok": False, "error_code": "image_unavailable"}
            self.report(name, args if data["ok"] else {}, data)
            result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                      "isError": not data["ok"]}
            if image:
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
        scope = _Scope.capture(runtime, runtime.active_session())
        self.session_id = scope.session_id
        self.level = scope.level
        self.sources = scope.sources
        self.pages = scope.pages
        self.project_id = scope.project_id
        self.directory = scope.directory
        self.mode = "analysis"
        self._file_baselines = {}
        runtime._register_mcp_pair(self.session_id, self)

    def available(self):
        return self.runtime.mcp_tools(grant=self) if self.active else {}

    def call(self, name, args, *, request_id=None):
        if not self.active:
            return {"ok": False, "error_code": "revoked", "executed": False}
        if not isinstance(args, dict):
            return {"ok": False, "error_code": "invalid_arguments", "executed": False}
        if name in ("search_project_files", "edit_project_file"):
            return {"ok": False, "error_code": "not_authorized", "reason": "caller_not_allowed", "executed": False}
        if name == "read_project_file" and ("start_line" in args or "end_line" in args):
            return {"ok": False, "error_code": "invalid_arguments", "reason": "unexpected_field",
                    "field": "arguments", "executed": False}
        if name == "observe_plot" or (name == "preview" and args.get("image")):
            confirm = getattr(self.runtime, "confirm_mcp_image", None)
            try:
                allowed = confirm and confirm(f"允许向 MCP 客户端「{_display(self.client)}」发送本次图像？")
            except Exception:
                allowed = False
            if allowed is not True:
                return {"ok": False, "error_code": "image_declined", "executed": False}
        if not self.active:
            return {"ok": False, "error_code": "revoked", "executed": False}
        result = self.runtime.execute_tool(
            name, args, session_id=self.session_id, caller="mcp", caller_id=self.connection_id,
            mcp_grant=self, mcp_request_id=request_id,
        )
        if name == "read_project_file":
            result = self._record_file_read(args, result)
        if "error_code" not in result and not result.get("ok"):
            result["error_code"] = "action_failed"
        return result

    def _record_file_read(self, args, result):
        """A digest accompanying a partial response must never authorize replacement."""
        project, path = args.get("project_id"), args.get("path")
        if not isinstance(project, str) or not isinstance(path, str):
            return result
        self._file_baselines.pop((project, path), None)
        if not self.active or not result.get("ok"):
            return result
        text, digest = result.get("content"), result.get("file_digest")
        complete = (result.get("project_id") == project and result.get("path") == path
                    and not result.get("truncated") and isinstance(text, str)
                    and hashlib.sha256(text.encode("utf-8")).hexdigest() == digest)
        if complete:
            self._file_baselines[(project, path)] = digest
        return dict(result, complete=complete)

    def has_file_baseline(self, project_id, path, baseline):
        return bool(self.active and baseline and self._file_baselines.get((project_id, path)) == baseline)

    def take_image(self, image_id):
        if not self.active or not image_id:
            return None
        return self.runtime.take_image(image_id, caller_id=self.connection_id, session_id=self.session_id)

    def lock_to_analysis(self):
        self.mode = "analysis"
        return None

    def revoke(self):
        self.active = False
        self._file_baselines.clear()

