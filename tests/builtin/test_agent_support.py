# -*- coding: utf-8 -*-
"""R9 builtin.agent 测试辅助：合成数据、2D/3D 交互探针工程与工具驱动写入。"""
from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np


def write_synthetic_npz(path: Path, *, shape: Tuple[int, int, int, int] = (4, 3, 5, 4)) -> Path:
    nx, ny, ne, nt = shape
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    kx = np.linspace(-1.6, 1.6, nx, dtype=np.float64)
    ky = np.linspace(-2.0, 2.0, ny, dtype=np.float64)
    energy = np.linspace(1.6, -1.6, ne, dtype=np.float64)
    scan = np.linspace(0.0, 60.0, nt, dtype=np.float64)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        str(target),
        sample=data,
        kx=kx,
        ky=ky,
        E=energy,
        time=scan,
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return target


def probe_manifest(
    project_id: str = "probe.interactive",
    *,
    version: str = "0.1.0",
    include_selftest: bool = True,
    export_formats: Tuple[str, ...] = ("csv",),
) -> Dict[str, Any]:
    selftest = {}
    if include_selftest:
        selftest = {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"}
    return {
        "manifest_version": 2,
        "id": project_id,
        "name": "探针 2D/3D 交互插件",
        "version": version,
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "description": "合成测试用 2D/3D 交互插件：按钮、拖点、3D 射线、叠加层、导出与热重载状态恢复。",
        "author": "tests",
        "provides_services": [],
        "consumes_services": [
            {"service_id": "core.shell", "version": ">=2.0,<3.0", "optional": False},
            {"service_id": "core.workspace", "version": ">=2.0,<3.0", "optional": False},
            {"service_id": "core.data", "version": ">=2.0,<3.0", "optional": False},
            {"service_id": "core.canvas", "version": ">=2.0,<3.0", "optional": False},
        ],
        "contributes": {
            "ui_slots": ["sidebar.right.cards"],
            "page_types": ["probe:interactive"],
            "canvas_tools": ["probe:drag"],
            "agent_tools": ["probe.run"],
        },
        "permissions": ["read_data", "workspace_write", "canvas_interact"],
        "selftest": selftest,
    }


PROBE_ENTRY = r'''# -*- coding: utf-8 -*-
"""合成 2D/3D 交互探针插件（测试用真实代码，经离屏子进程自测与试用热加载）。"""
from PyQt5.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.canvas import EventAction, Rect2D
from bandscope.contracts.persistence import ExportPayload
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.ui import AnchorSpec, SlotContribution

PAGE_KIND = "probe:interactive"
TOOL_ID = "probe:drag"
DEFAULT_MARKER = "__MARKER__"
RAISE_ON_ACTIVATE = __RAISE_ON_ACTIVATE__


class InteractiveController:
    def __init__(self, view_id, page, parent_widget, ctx):
        self.view_id = view_id
        self.page = page
        self.value = 0
        self.disposed = 0
        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        self._widget = QWidget(parent)
        self._widget.setObjectName("probe_interactive_page")
        box = QVBoxLayout(self._widget)
        box.addWidget(QLabel("探针交互结果页", self._widget))
        self.page_button = QPushButton("写入页面值", self._widget)
        self.page_button.setObjectName("probe_page_button")
        self.page_button.clicked.connect(self._bump)
        box.addWidget(self.page_button)
        self.layer = None
        canvas = None
        workspace = None
        try:
            from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE
            canvas = ctx.get_service(CORE_CANVAS, required=False) if ctx is not None else None
            workspace = ctx.get_service(CORE_WORKSPACE, required=False) if ctx is not None else None
        except Exception:
            canvas = None
            workspace = None
        if canvas is not None and view_id:
            try:
                self.layer = canvas.acquire_overlay_layer(view_id, "probe.interactive.layer", z_order=55)
                self.layer.add(Rect2D("probe-rect", 0.1, 0.2, 0.4, 0.6))
            except Exception:
                self.layer = None
        self._workspace = workspace

    def _bump(self, _checked=False):
        self.value += 1
        if self._workspace is not None and self.page is not None:
            try:
                self._workspace.update_page_params(
                    self.page.page_id, {"probe_value": int(self.value)}, recompute=True
                )
            except Exception:
                pass

    def widget(self):
        return self._widget

    def export_view_state(self):
        return {"schema_version": 1, "value": int(self.value)}

    def restore_view_state(self, state):
        if isinstance(state, dict):
            self.value = int(state.get("value", self.value))

    def dispose(self):
        if self.disposed:
            return
        self.disposed += 1
        content = self._widget
        self._widget = None
        if content is not None:
            content.hide()
            content.setParent(None)
            content.deleteLater()


class ProbePageProvider:
    page_kind = PAGE_KIND
    display_name = "探针交互结果页"
    requires_source = False
    can_duplicate = True
    surface_kind = "custom_widget"
    export_formats = __EXPORT_FORMATS__
    owner_plugin_id = "probe.interactive"

    def __init__(self):
        self.controllers = []

    def create_initial_params(self, init_args, ctx):
        return dict(init_args.get("params") or {})

    def compute_render_model(self, page, data, cancel):
        return None

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        controller = InteractiveController(view_id, page, parent_widget, ctx)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page):
        return dict(page.provenance.get("params") or {})

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        if format_id == "csv":
            return ExportPayload(
                format_id="csv",
                suggested_filename="probe.csv",
                mime_type="text/csv",
                text="x,y\n1,2\n",
            )
        raise RuntimeError("unsupported format")


class DragTool:
    tool_id = TOOL_ID
    exclusivity_group = "pointer_tool"

    def __init__(self):
        self.points = []
        self.activated = []
        self.deactivated = []

    def on_activate(self, view_id):
        self.activated.append(view_id)

    def on_deactivate(self, view_id, reason="preempted"):
        self.deactivated.append((view_id, reason))

    def on_pointer_event(self, event):
        if event.phase == "press" and event.button == "left":
            if hasattr(event, "data_xy"):
                self.points.append(("2d", event.data_xy))
            elif hasattr(event, "ray"):
                self.points.append(("3d", event.ray))
            return EventAction.CONSUME
        if event.phase == "move" and getattr(event, "button", "left") == "left":
            return EventAction.CONSUME
        return EventAction.PASS_THROUGH


class ProbeToolProvider:
    tool_id = TOOL_ID
    title = "探针拖点"
    anchor_id = None

    def __init__(self, tool):
        self.tool = tool


def make_probe_button(parent, ctx):
    button = QPushButton("探针按钮", parent if isinstance(parent, QWidget) else None)
    button.setObjectName("probe_button")
    button.setProperty("probe_click_count", 0)
    button.clicked.connect(lambda checked=False, b=button: b.setProperty(
        "probe_click_count", int(b.property("probe_click_count") or 0) + 1))
    return button


class Plugin(BandScopePlugin):
    def __init__(self):
        self.marker = DEFAULT_MARKER
        self.ctx = None
        self.tool = DragTool()
        self.provider = None
        self._closed = False
        self.activated_count = 0

    def activate(self, ctx):
        self.ctx = ctx
        self.activated_count += 1
        if RAISE_ON_ACTIVATE:
            raise RuntimeError("probe activation exploded")
        self.provider = ProbePageProvider()
        ctx.contribute("ext.page_types", self.provider)
        ctx.contribute("ext.canvas_tools", ProbeToolProvider(self.tool))
        ctx.contribute(
            "ui.slot",
            SlotContribution(
                item_id="probe.button",
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=15.0,
                widget_factory=make_probe_button,
            ),
        )
        ctx.contribute(
            "agent.tools",
            AgentToolContribution(
                tool_id="probe.run",
                title="探针运行",
                description_plain="返回插件当前标记，用于验证动态工具目录与热重载状态。",
                handler=lambda payload=None: {"ok": True, "marker": self.marker},
                parameters_schema={"type": "object", "properties": {}, "required": []},
                op_class=AuthorizationClass.PROJECT_EDIT,
            ),
        )

    def deactivate(self):
        self._closed = True

    def export_state(self):
        return {"schema_version": 1, "marker": self.marker, "value": int(self.activated_count)}

    def restore_state(self, state):
        if isinstance(state, dict):
            self.marker = str(state.get("marker", self.marker))
'''


def probe_entry_source(
    *,
    marker: str = "initial-v1",
    raise_on_activate: bool = False,
    export_formats: Tuple[str, ...] = ("csv",),
) -> str:
    return (
        PROBE_ENTRY
        .replace("__MARKER__", marker)
        .replace("__RAISE_ON_ACTIVATE__", "True" if raise_on_activate else "False")
        .replace("__EXPORT_FORMATS__", json.dumps(list(export_formats)))
    )


PROBE_NUMERIC_JSON = {
    "schema": 1,
    "entry": "numeric_selftest.py",
    "function": "run",
    "timeout": 10,
    "tests": [
        {
            "name": "double_and_shift",
            "inputs": {"x": [1.0, 2.0, 3.0]},
            "params": {"k": 2.0, "b": 0.5},
            "expected": {"y": [2.5, 4.5, 6.5]},
        }
    ],
}

PROBE_NUMERIC_PY = (
    "def run(inputs, params):\n"
    "    return {'y': inputs['x'] * params.get('k', 1.0) + params.get('b', 0.0)}\n"
)

# 离屏交互自测脚本：只用 TestHarnessDriver 公开方法（按钮点击用本地控件验证宿主能力，
# 2D/3D 指针交互、叠加层列表、工作区状态、热重载与卸载零残留全部经宿主驱动）。
PROBE_UI_SELFTEST_PY = '''def run(driver):
    source = driver.load_synthetic_data("2d")
    assert source
    assert driver.load_synthetic_data("3d")
    assert driver.load_synthetic_data("4d_scan")

    # 先调用一次宿主查询确保离屏子进程内已创建 QApplication，再创建本地按钮。
    driver.find_slot_widgets("sidebar.right.cards")
    from PyQt5.QtWidgets import QPushButton
    clicked = {"n": 0}
    button = QPushButton("selftest click me")
    button.setObjectName("probe_selftest_button")
    button.clicked.connect(lambda _checked=False: clicked.__setitem__("n", clicked["n"] + 1))
    assert driver.click_widget("probe_selftest_button") is True
    assert clicked["n"] == 1
    button.deleteLater()

    action = driver.dispatch_2d_pointer("selftest-view-2d", "press", data_xy=(0.1, 0.2))
    assert action in ("consume", "pass_through"), action
    driver.dispatch_2d_pointer("selftest-view-2d", "move", data_xy=(0.2, 0.3))
    driver.dispatch_2d_pointer("selftest-view-2d", "release", data_xy=(0.2, 0.3))

    action3 = driver.dispatch_3d_pointer("selftest-view-3d", "press", viewport_xy=(0.5, 0.5))
    assert action3 in ("consume", "pass_through"), action3
    driver.dispatch_3d_pointer("selftest-view-3d", "release", viewport_xy=(0.5, 0.5))

    overlays = list(driver.overlays("selftest-view-2d"))
    assert overlays == [], overlays
    workspace = driver.workspace()
    assert isinstance(workspace, dict) and "views" in workspace

    reloaded = driver.trigger_hot_reload()
    assert reloaded.get("ok") is True, reloaded
    unloaded = driver.unload_plugin()
    assert unloaded.get("ok") is True, unloaded
'''


def write_probe_project(
    runtime_obj: Any,
    *,
    project_id: str = "probe.interactive",
    version: str = "0.1.0",
    marker: str = "initial-v1",
    include_selftest: bool = True,
    raise_on_activate: bool = False,
    export_formats: Tuple[str, ...] = ("csv",),
    entry_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Create or update a probe project through the agent project tools."""
    manifest = probe_manifest(
        project_id, version=version, include_selftest=include_selftest, export_formats=export_formats
    )
    create = runtime_obj.execute_tool(
        "write_project_file",
        {
            "project_id": project_id,
            "path": "plugin.json",
            "content": json.dumps(manifest, ensure_ascii=False, indent=2),
            "baseline": "",
            "request_id": "create-" + project_id,
        },
    )
    if not create.get("ok"):
        # Project exists already: update plugin.json with the current project digest baseline.
        current = runtime_obj.execute_tool("read_project_file", {"project_id": project_id, "path": "plugin.json"})
        assert current.get("ok"), current
        create = runtime_obj.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": "plugin.json",
                "content": json.dumps(manifest, ensure_ascii=False, indent=2),
                "baseline": current["project_digest"],
                "request_id": "update-manifest-" + project_id,
            },
        )
    assert create.get("ok"), create
    digest = create["project_digest"]
    entry = entry_override if entry_override is not None else probe_entry_source(
        marker=marker, raise_on_activate=raise_on_activate, export_formats=export_formats
    )
    files = {"entry.py": entry}
    if include_selftest:
        files.update({
            "tests/selftest.json": json.dumps(PROBE_NUMERIC_JSON, ensure_ascii=False, indent=2),
            "numeric_selftest.py": PROBE_NUMERIC_PY,
            "tests/ui_selftest.py": PROBE_UI_SELFTEST_PY,
        })
    last = create
    for rel, content in files.items():
        result = runtime_obj.execute_tool(
            "write_project_file",
            {
                "project_id": project_id,
                "path": rel,
                "content": content,
                "baseline": digest,
                "request_id": "write-" + rel,
            },
        )
        assert result.get("ok"), result
        digest = result["project_digest"]
        last = result
    return {"digest": digest, "create": create, "last": last, "manifest": manifest}
