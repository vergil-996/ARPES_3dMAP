# -*- coding: utf-8 -*-
"""实时插件契约自省：直接读取 bandscope/contracts/ 与实时槽位/锚点表。

绝不把文档手工抄进常量：每次调用都重新解析契约源码（AST），并从冻结契约模块读取
SLOT_IDS / ANCHOR_IDS / ANCHOR_POSITIONS / 扩展点 / 授权矩阵；范例由当前表实时生成，
另列出仓库内真实存在的范例插件入口路径。
"""
from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Tuple

PACKAGE_DIR = Path(__file__).resolve().parent
BANDSCOPE_DIR = PACKAGE_DIR.parents[1]
CONTRACTS_DIR = BANDSCOPE_DIR / "contracts"
REPO_ROOT = BANDSCOPE_DIR.parent


def contracts_dir() -> Path:
    return CONTRACTS_DIR


def _module_doc(node: ast.Module) -> str:
    try:
        value = ast.get_docstring(node, clean=True)
    except Exception:
        value = None
    if not value:
        return ""
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    return " ".join(lines[:4])[:400]


def _annotation(node: Any) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except Exception:
        return getattr(node, "id", "")


def _args(args: ast.arguments) -> str:
    parts: List[str] = []
    posonly = list(getattr(args, "posonlyargs", []) or [])
    normal = list(args.args or [])
    defaults = [None] * (len(posonly) + len(normal) - len(args.defaults or [])) + list(args.defaults or [])
    for index, item in enumerate(posonly + normal):
        text = item.arg
        ann = _annotation(item.annotation)
        if ann:
            text += ": " + ann
        default = defaults[index] if index < len(defaults) else None
        if default is not None:
            try:
                text += " = " + ast.unparse(default)
            except Exception:
                text += " = ..."
        parts.append(text)
    if args.vararg is not None:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    for item, default in zip(args.kwonlyargs or [], args.kw_defaults or []):
        text = item.arg
        ann = _annotation(item.annotation)
        if ann:
            text += ": " + ann
        if default is not None:
            try:
                text += " = " + ast.unparse(default)
            except Exception:
                text += " = ..."
        parts.append(text)
    if args.kwarg is not None:
        parts.append("**" + args.kwarg.arg)
    return ", ".join(parts)


def _signature(node: Any) -> str:
    returns = _annotation(getattr(node, "returns", None))
    text = "def " + node.name + "(" + _args(node.args) + ")"
    if returns:
        text += " -> " + returns
    return text


def parse_contract_module(path: Path) -> Dict[str, Any]:
    """Parse one contract source file into pure data (no import, no execution)."""
    try:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
    except (OSError, SyntaxError):
        return {"name": path.stem, "path": str(path), "error": "unreadable", "classes": [], "functions": [], "constants": []}
    info: Dict[str, Any] = {
        "name": path.stem,
        "path": str(path),
        "doc": _module_doc(tree),
        "classes": [],
        "functions": [],
        "constants": [],
    }
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            cls: Dict[str, Any] = {
                "name": node.name,
                "bases": [_annotation(base) for base in node.bases],
                "doc": (ast.get_docstring(node, clean=True) or "").strip().split("\n")[0][:300],
                "fields": [],
                "methods": [],
            }
            for child in node.body:
                if isinstance(child, ast.AnnAssign) and isinstance(child.target, ast.Name):
                    default_text = ""
                    if child.value is not None:
                        try:
                            rendered = ast.unparse(child.value)
                            if len(rendered) <= 120:
                                default_text = " = " + rendered
                        except Exception:
                            default_text = ""
                    cls["fields"].append(child.target.id + ": " + _annotation(child.annotation) + default_text)
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    cls["methods"].append(_signature(child))
            info["classes"].append(cls)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            info["functions"].append(_signature(node))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    name = target.id
                    summary = ""
                    try:
                        value = ast.literal_eval(node.value)
                    except Exception:
                        value = None
                    if isinstance(value, (tuple, list)) and value and all(isinstance(item, str) for item in value[:20]):
                        summary = " = " + json.dumps(list(value[:40]), ensure_ascii=False)
                    info["constants"].append((name, summary))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            info["constants"].append((node.target.id, ""))
    return info


def _contract_modules() -> List[Dict[str, Any]]:
    if not CONTRACTS_DIR.is_dir():
        return []
    modules: List[Dict[str, Any]] = []
    for path in sorted(CONTRACTS_DIR.glob("*.py")):
        if path.name == "__init__.py":
            continue
        modules.append(parse_contract_module(path))
    return modules


def _live_tables() -> Dict[str, Any]:
    """Read the authoritative live constants from the frozen contract modules."""
    try:
        from bandscope.contracts import agent as agent_contract
        from bandscope.contracts import plugin as plugin_contract
        from bandscope.contracts import services as services_contract
        from bandscope.contracts import ui as ui_contract
    except Exception as exc:  # pragma: no cover - contract layer must exist
        return {"error": "无法读取冻结契约模块：" + str(exc)}
    matrix: Dict[str, Dict[str, str]] = {}
    for cls in agent_contract.AuthorizationClass:
        row: Dict[str, str] = {}
        for lvl in agent_contract.AuthorizationLevel:
            row[lvl.value] = agent_contract.authorization_decision(cls, lvl).value
        matrix[cls.value] = row
    extension_points = [name for name in dir(services_contract) if name.startswith("EXT_")]
    shell_contract = [name for name in dir(ui_contract.IShellService) if not name.startswith("_")]
    contribution_fields = list(getattr(plugin_contract.PluginContributions, "__dataclass_fields__", {}).keys())
    return {
        "slots": list(ui_contract.SLOT_IDS),
        "anchors": {key: list(value) for key, value in ui_contract.ANCHOR_IDS.items()},
        "anchor_positions": list(ui_contract.ANCHOR_POSITIONS),
        "regions": list(ui_contract.REGION_IDS),
        "extension_points": {name: getattr(services_contract, name) for name in extension_points},
        "core_services": {
            "required": list(services_contract.REQUIRED_CORE_SERVICES),
            "optional": list(services_contract.OPTIONAL_CORE_SERVICES),
            "all": list(services_contract.ALL_CORE_SERVICES),
            "contract_version": services_contract.SERVICE_CONTRACT_VERSION,
        },
        "max_views": services_contract.MAX_VIEWS,
        "events": {
            name: getattr(services_contract, name)
            for name in dir(services_contract)
            if name.startswith("EVENT_")
        },
        "authorization": matrix,
        "plugin_constants": {
            "manifest_version": plugin_contract.MANIFEST_VERSION,
            "api_version": plugin_contract.API_VERSION,
            "requires_app": plugin_contract.REQUIRES_APP,
            "plugin_id_pattern": plugin_contract.PLUGIN_ID_PATTERN.pattern,
        },
        "contrib_extension_points": {
            "ui_slots": "ui.slot",
            "page_types": "ext.page_types",
            "canvas_tools": "ext.canvas_tools",
            "exporters": "ext.exporters",
            "agent_tools": "agent.tools",
            "settings_pages": "ext.settings_pages",
            "volume_display_hooks": "ext.volume_display_hooks",
        },
        "PluginContributions_fields": contribution_fields,
        "IShellService_methods": shell_contract,
    }


def _find_example_paths() -> List[str]:
    """List real plugin entry files on disk (paths only; never imports other plugins)."""
    found: List[str] = []
    builtin_root = BANDSCOPE_DIR / "builtin"
    if builtin_root.is_dir():
        for child in sorted(builtin_root.iterdir()):
            if not child.is_dir() or child.name in ("agent", "__pycache__"):
                continue
            for rel in ("entry.py", "plugin.json", "providers.py"):
                target = child / rel
                if target.is_file():
                    found.append(target.relative_to(REPO_ROOT).as_posix())
    plugins_root = REPO_ROOT / "plugins"
    if plugins_root.is_dir():
        for child in sorted(plugins_root.iterdir()):
            if not child.is_dir():
                continue
            entry = child / "entry.py"
            if entry.is_file() and (child / "plugin.json").is_file():
                found.append(entry.relative_to(REPO_ROOT).as_posix())
    return found[:32]


def _example_manifest(tables: Mapping[str, Any]) -> str:
    constants = tables.get("plugin_constants", {})
    payload = {
        "manifest_version": constants.get("manifest_version", 2),
        "id": "my_interactive_plugin",
        "name": "我的交互插件",
        "version": "1.0.0",
        "api_version": constants.get("api_version", "2.0"),
        "requires_app": constants.get("requires_app", ">=2.0.0,<3.0.0"),
        "entry_point": "entry:Plugin",
        "description": "在 2D/3D 原图上拖点并打开独立交互结果页。",
        "author": "User",
        "provides_services": [],
        "consumes_services": [
            {"service_id": "core.shell", "version": ">=2.0,<3.0", "optional": False},
            {"service_id": "core.workspace", "version": ">=2.0,<3.0", "optional": False},
            {"service_id": "core.data", "version": ">=2.0,<3.0", "optional": False},
            {"service_id": "core.canvas", "version": ">=2.0,<3.0", "optional": False},
        ],
        "contributes": {
            "ui_slots": ["sidebar.right.cards"],
            "page_types": ["my_interactive_plugin:fit_view"],
            "canvas_tools": ["my_interactive_plugin:drag_points"],
            "exporters": [],
            "agent_tools": ["my_interactive_plugin:run_fit"],
            "settings_pages": [],
        },
        "permissions": ["read_data", "workspace_write", "canvas_interact"],
        "selftest": {
            "numeric": "tests/selftest.json",
            "interaction": "tests/ui_selftest.py",
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def _example_code(tables: Mapping[str, Any]) -> str:
    anchors = tables.get("anchors", {})
    card_anchor = "anchor:card.denoise"
    for item in anchors.get("sidebar.right.cards", []):
        if item == "anchor:card.denoise":
            card_anchor = item
    ext = tables.get("contrib_extension_points", {})
    views = tables.get("max_views", 6)
    ui_ep = ext.get("ui_slots")
    page_ep = ext.get("page_types")
    tool_ep = ext.get("canvas_tools")
    agent_ep = ext.get("agent_tools")
    lines = [
        "# -*- coding: utf-8 -*-",
        "# 由 inspect_plugin_contracts 按当前冻结契约实时生成的 2D/3D 交互插件骨架。",
        "# 扩展点：ui_slot=" + str(ui_ep) + " page_types=" + str(page_ep)
        + " canvas_tools=" + str(tool_ep) + " agent_tools=" + str(agent_ep),
        "from PyQt5.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget",
        "",
        "from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass",
        "from bandscope.contracts.canvas import EventAction",
        "from bandscope.contracts.plugin import BandScopePlugin",
        "from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE",
        "from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate",
        "",
        "",
        "class FitPageProvider:",
        "    page_kind = 'my_interactive_plugin:fit_view'",
        "    display_name = '交互拟合结果页'",
        "    requires_source = False  # 支持直接制作无数据来源的自定义交互页",
        "    can_duplicate = True",
        "    surface_kind = 'custom_widget'",
        "    export_formats = ()  # 声明真实支持的格式后才走 core.export",
        "",
        "    def create_initial_params(self, init_args, ctx):",
        "        return dict(init_args.get('params') or {})",
        "",
        "    def compute_render_model(self, page, data, cancel):",
        "        return None",
        "",
        "    def create_view_controller(self, view_id, page, parent_widget, ctx):",
        "        widget = QWidget(parent_widget if isinstance(parent_widget, QWidget) else None)",
        "        widget.setObjectName('my_interactive_plugin_page')",
        "        box = QVBoxLayout(widget)",
        "        box.addWidget(QLabel('拟合结果', widget))",
        "        return _Controller(widget)",
        "",
        "    def serialize_page(self, page):",
        "        return dict(page.provenance.get('params') or {})",
        "",
        "    def deserialize_page(self, payload, schema_version):",
        "        return dict(payload or {})",
        "",
        "    def export_payload(self, page, format_id, data):",
        "        raise RuntimeError('未声明导出格式')",
        "",
        "",
        "class _Controller:",
        "    def __init__(self, widget):",
        "        self._widget = widget",
        "        self._state = {}",
        "",
        "    def widget(self):",
        "        return self._widget",
        "",
        "    def export_view_state(self):",
        "        return dict(self._state)",
        "",
        "    def restore_view_state(self, state):",
        "        self._state = dict(state or {})",
        "",
        "    def dispose(self):",
        "        if self._widget is not None:",
        "            self._widget.hide()",
        "            self._widget.setParent(None)",
        "            self._widget = None",
        "",
        "",
        "class DragTool:",
        "    tool_id = 'my_interactive_plugin:drag_points'",
        "    exclusivity_group = 'pointer_tool'",
        "",
        "    def on_activate(self, view_id):",
        "        pass",
        "",
        "    def on_deactivate(self, view_id, reason='preempted'):",
        "        pass",
        "",
        "    def on_pointer_event(self, event):",
        "        if event.phase == 'press' and event.button == 'left':",
        "            return EventAction.CONSUME",
        "        return EventAction.PASS_THROUGH",
        "",
        "",
        "class ToolProvider:",
        "    tool_id = 'my_interactive_plugin:drag_points'",
        "    title = '拖点拟合'",
        "    anchor_id = None",
        "",
        "    def __init__(self, tool):",
        "        self.tool = tool",
        "",
        "",
        "class Plugin(BandScopePlugin):",
        "    def activate(self, ctx):",
        "        self._ctx = ctx",
        "        canvas = ctx.get_service(CORE_CANVAS, required=False)",
        "        workspace = ctx.get_service(CORE_WORKSPACE, required=False)",
        "        provider = FitPageProvider()",
        "        tool = DragTool()",
        "        ctx.contribute('" + str(page_ep) + "', provider)",
        "        ctx.contribute('" + str(tool_ep) + "', ToolProvider(tool))",
        "        # 叠加层归属由调用方上下文决定（不传 owner_plugin_id）：",
        "        # canvas.acquire_overlay_layer(view_id, 'my_interactive_plugin:layer', z_order=50)",
        "        # 空白视图（Level 1）：workspace.open_empty_view() 不进页面树，满 " + str(views) + " 格返回 view_limit",
        "        # 复制视图：workspace.duplicate_page() 独立页面状态，共享只读输入",
        "        # 页面状态写回：workspace.update_page_params(page_id, params, recompute=True)",
        "        ctx.contribute(",
        "            '" + str(ui_ep) + "',",
        "            SlotContribution(",
        "                item_id='my_interactive_plugin:button',",
        "                slot_id='sidebar.right.cards',",
        "                anchor=AnchorSpec(relative_to='" + str(card_anchor) + "', position='after'),",
        "                order=50.0,",
        "                when=VisibilityPredicate(has_source=True),",
        "                widget_factory=_make_button,",
        "            ),",
        "        )",
        "        ctx.contribute(",
        "            '" + str(agent_ep) + "',",
        "            AgentToolContribution(",
        "                tool_id='my_interactive_plugin:run_fit',",
        "                title='运行拟合',",
        "                description_plain='读取当前 2D 指针控制点并复制一个独立视图展示拟合。',",
        "                handler=lambda payload=None: {'ok': True, 'page_id': (payload or {}).get('page_id', '')},",
        "                parameters_schema={'type': 'object', 'properties': {'page_id': {'type': 'string'}}, 'required': []},",
        "                op_class=AuthorizationClass.PROJECT_EDIT,",
        "            ),",
        "        )",
        "",
        "",
        "def _make_button(parent, ctx):",
        "    button = QPushButton('运行拟合', parent if isinstance(parent, QWidget) else None)",
        "    button.setObjectName('my_interactive_plugin_run')",
        "    return button",
        "",
    ]
    return "\n".join(lines)


def _selftest_example() -> str:
    lines = [
        "# tests/ui_selftest.py —— 由内核 selftest_runner 在 QT_QPA_PLATFORM=offscreen 子进程里执行",
        "def run(driver):",
        "    source_id = driver.load_synthetic_data('2d')",
        "    assert source_id",
        "    widgets = driver.find_slot_widgets('sidebar.right.cards', anchor_id='anchor:card.denoise')",
        "    assert driver.click_widget('my_interactive_plugin_run') is True",
        "    action = driver.dispatch_2d_pointer('view-1', 'press', data_xy=(0.1, 0.2))",
        "    assert action in ('consume', 'pass_through')",
        "    driver.dispatch_2d_pointer('view-1', 'move', data_xy=(0.3, 0.4))",
        "    driver.dispatch_2d_pointer('view-1', 'release', data_xy=(0.3, 0.4))",
        "    driver.dispatch_3d_pointer('view-2', 'press', viewport_xy=(0.5, 0.5))",
        "    state = driver.trigger_hot_reload()",
        "    assert state.get('ok') is True",
        "    result = driver.unload_plugin()",
        "    assert result.get('ok') is True",
    ]
    return "\n".join(lines)


def _render_module(module: Mapping[str, Any], *, detail: bool = True) -> str:
    lines: List[str] = []
    name = module.get("name", "")
    lines.append("## contracts/" + str(name) + ".py")
    if module.get("doc"):
        lines.append("说明：" + str(module["doc"]))
    if module.get("error"):
        lines.append("（无法解析该模块）")
        return "\n".join(lines)
    for cls in module.get("classes", []):
        bases = "（" + ", ".join(cls["bases"]) + "）" if cls.get("bases") else ""
        lines.append("class " + cls["name"] + bases)
        if cls.get("doc"):
            lines.append("  " + cls["doc"])
        if detail:
            for item in cls.get("fields", []):
                lines.append("  字段 " + item)
            for item in cls.get("methods", []):
                lines.append("  " + item)
    if detail and module.get("functions"):
        lines.append("函数：")
        for item in module.get("functions", []):
            lines.append("  " + item)
    return "\n".join(lines)


def _render_slots(tables: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    for slot_id in tables.get("slots", []):
        anchors = tables.get("anchors", {}).get(slot_id, [])
        lines.append("- " + slot_id + ": " + (", ".join(anchors) if anchors else "（无标准锚点）"))
    return lines


def _render_matrix(matrix: Mapping[str, Mapping[str, str]]) -> List[str]:
    lines = ["| op_class | ask | auto | always |", "|---|---|---|---|"]
    for op_class, row in matrix.items():
        lines.append("| " + op_class + " | " + str(row.get("ask")) + " | " + str(row.get("auto")) + " | " + str(row.get("always")) + " |")
    return lines


def _render_detail_for(names: Sequence[str], modules: Sequence[Mapping[str, Any]], tables: Mapping[str, Any]) -> List[str]:
    lines: List[str] = []
    for module in modules:
        if module.get("name") in names:
            lines.append(_render_module(module))
            lines.append("")
    return lines


def inspect_plugin_contracts(topic: str = "") -> str:
    """Return live contract documentation for a topic (re-read from disk every call)."""
    modules = _contract_modules()
    tables = _live_tables()
    key = str(topic or "").strip().lower()
    if tables.get("error"):
        return str(tables["error"])

    if not key:
        lines: List[str] = [
            "BandScope 2.0 实时契约索引（每次查询直接读取 bandscope/contracts/ 与实时槽位/锚点表）",
            "",
            "### 契约模块",
        ]
        for module in modules:
            lines.append("- contracts/" + str(module.get("name")) + ".py：" + (module.get("doc") or "（无模块说明）"))
        lines.append("")
        lines.append("### 冻结协议常量")
        constants = tables["plugin_constants"]
        lines.append("- manifest_version=" + str(constants["manifest_version"]) + " api_version=" + str(constants["api_version"])
                     + " requires_app=" + str(constants["requires_app"]) + " id_pattern=" + str(constants["plugin_id_pattern"]))
        lines.append("- core services: " + ", ".join(tables["core_services"]["all"]))
        lines.append("- MAX_VIEWS=" + str(tables["max_views"]))
        lines.append("")
        lines.append("### 槽位与标准锚点（实时读取 contracts/ui.py）")
        lines.extend(_render_slots(tables))
        lines.append("")
        lines.append("### 扩展点")
        for name, value in tables["extension_points"].items():
            lines.append("- " + name + " = " + str(value))
        lines.append("")
        lines.append("### 三档授权矩阵（实时查 contracts/agent.py）")
        lines.extend(_render_matrix(tables["authorization"]))
        lines.append("")
        lines.append("### 主题")
        lines.append("slots / anchors / services / plugin / data / compute / canvas / persistence / agent / authorization / errors / examples / all")
        lines.append("")
        lines.append("### 真实范例路径（只列路径，不导入其他插件）")
        for path in _find_example_paths():
            lines.append("- " + path)
        return "\n".join(lines)

    aliases = {
        "core": "services", "service": "services", "contract": "all", "overview": "",
        "slots": "ui", "slot": "ui", "anchor": "ui", "anchors": "ui", "ui": "ui",
        "tools": "agent", "tool": "agent", "agent_tools": "agent", "agent.tools": "agent",
        "overlay": "canvas", "overlays": "canvas", "canvas_tool": "canvas", "canvas_tools": "canvas",
        "pointer": "canvas", "page": "canvas", "page_type": "canvas", "page_types": "canvas",
        "error": "errors", "errors": "errors", "codes": "errors",
        "example": "examples", "examples": "examples", "quickstart": "examples", "template": "examples",
        "authorization": "authorization", "auth": "authorization", "policy": "authorization",
        "matrix": "authorization", "levels": "authorization",
        "manifest": "plugin", "lifecycle": "plugin", "plugin": "plugin",
        "snapshot": "data", "compute": "compute", "tasks": "compute",
        "recipe": "persistence", "export": "persistence", "persistence": "persistence",
        "all": "all",
    }
    target = aliases.get(key, key)

    if target == "examples":
        lines = ["# 按当前契约实时生成的范例", "", "## plugin.json", "~~~json", _example_manifest(tables), "~~~",
                 "", "## entry.py", "~~~python", _example_code(tables), "~~~",
                 "", "## tests/ui_selftest.py", "~~~python", _selftest_example(), "~~~",
                 "", "## 仓库内真实范例路径"] + _find_example_paths()
        return "\n".join(lines)
    if target == "authorization":
        lines = ["# 三档授权矩阵（contracts/agent.py）"] + _render_matrix(tables["authorization"]) + [
            "", "强制界面点击/用户选择：install, replace_core_provider, choice 在任何档位都由用户本人确认。",
            "auto/always 下 first_load/reload 须绑定「静态检查 + 离屏自测通过且内容摘要一致」的证据。"]
        return "\n".join(lines)
    if target == "ui":
        lines = ["# 槽位与标准锚点（contracts/ui.py 实时表）"] + _render_slots(tables) + [
            "", "相对锚点位置：" + " / ".join(tables["anchor_positions"]),
            "规则：slot_id 必须来自上表；AnchorSpec.relative_to 必须是该槽位的标准锚点或本插件已贡献锚点。"]
        return "\n".join(lines)
    if target == "services":
        lines = ["# 核心服务契约（contracts/services.py + ui.py）",
                 "- 必需：" + ", ".join(tables["core_services"]["required"]),
                 "- 可选：" + ", ".join(tables["core_services"]["optional"]),
                 "- 契约版本：" + str(tables["core_services"]["contract_version"]),
                 "- 非契约方法经服务代理调用一律 not_authorized。",
                 "", "IShellService 方法（contracts/ui.py）：" + ", ".join(tables["IShellService_methods"]),
                 "", "扩展点："]
        for name, value in tables["extension_points"].items():
            lines.append("- " + name + " = " + str(value))
        lines.append("")
        lines.extend(_render_detail_for(["services", "ui"], modules, tables))
        return "\n".join(lines)
    if target == "all":
        parts = [
            "BandScope 2.0 契约全文摘要（实时解析）",
            inspect_plugin_contracts(""),
            "",
            inspect_plugin_contracts("examples"),
            "",
        ]
        for module in modules:
            parts.append(_render_module(module))
            parts.append("")
        return "\n".join(parts)

    candidate_files = {
        "plugin": ("plugin",), "data": ("data",), "compute": ("compute",),
        "services": ("services",), "ui": ("ui",), "canvas": ("canvas",),
        "persistence": ("persistence",), "agent": ("agent",), "errors": ("errors",),
    }
    wanted = candidate_files.get(target, (target,))
    selected = [module for module in modules if module.get("name") in wanted]
    matches: List[Tuple[Mapping[str, Any], List[str]]] = []
    for module in modules:
        hits: List[str] = []
        for cls in module.get("classes", []):
            blob = " ".join([cls["name"], cls.get("doc", "")] + list(cls.get("methods", []))).lower()
            if key in blob or key in cls["name"].lower():
                hits.append(cls["name"])
        for fn in module.get("functions", []):
            if key.split()[0] in fn.lower():
                hits.append(fn)
        if key in str(module.get("name", "")).lower() or key in str(module.get("doc", "")).lower():
            hits.append("module")
        if hits:
            matches.append((module, hits))
    lines = []
    if selected:
        for module in selected:
            lines.append(_render_module(module))
            lines.append("")
    elif matches:
        for module, hits in matches:
            lines.append(_render_module(module, detail=True))
            lines.append("匹配：" + ", ".join(hits[:20]))
            lines.append("")
    else:
        return ("未找到主题 " + repr(topic) + " 对应的契约内容。可用主题："
                "slots / anchors / services / plugin / data / compute / canvas / persistence / "
                "agent / authorization / errors / examples / all，或直接传 contracts 模块名/类名/方法名。")
    return "\n".join(lines).strip()


__all__ = ["inspect_plugin_contracts", "parse_contract_module", "contracts_dir"]
