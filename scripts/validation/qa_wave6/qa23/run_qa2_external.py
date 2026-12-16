# -*- coding: utf-8 -*-
"""R11B independent QA-2 acceptance (Wave 6): two pure external probe plugins.

This script is self-contained and independent from BandScope's built-in source
and from the existing test fixtures:
- it embeds its own two minimal external plugins that only use frozen
  bandscope.contracts + PyQt5;
- it boots an isolated KernelRuntime with a temporary data root, synthetic 4D
  data and QT_QPA_PLATFORM=offscreen;
- it enables the real source-level denoise pipeline (Gaussian node applied)
  before clicking the probe buttons under anchor:card.denoise.

Probe 1: button -> Level 1 empty view slot (not in page tree, view_limit at 6
views, draggable binding, button disappears after plugin deactivation).
Probe 2: button -> duplicate current view (independent colormap/display state,
shared read-only input, exact 6-view limit policy).
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent, QMimeData, QPoint, Qt
from PyQt5.QtGui import QDropEvent
from PyQt5.QtWidgets import QApplication, QPushButton, QWidget

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bandscope.builtin.workspace.view_grid import PAGE_MIME
from bandscope.builtin.workspace.widgets import (
    EmptySlotGuide,
    WorkspaceLeftPanel,
    WorkspaceViewGrid,
)
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_UI_SLOTS,
    MAX_VIEWS,
    ViewState,
)
from bandscope.kernel.lifecycle import KernelRuntime

OUT_ROOT = REPO_ROOT / ".local" / "outputs" / "wave6-b"
PLUGIN_ARTIFACT_ROOT = OUT_ROOT / "qa2-external-plugins"
REPORT_PATH = OUT_ROOT / "qa2-external-report.json"

PROBE_EMPTY_ID = "qa23.probe_empty_view"
PROBE_DUP_ID = "qa23.probe_duplicate_view"
EMPTY_BUTTON_NAME = "qa23_probe_empty_view_button"
DUP_BUTTON_NAME = "qa23_probe_duplicate_view_button"

_PROBE_HEADER = '''# -*- coding: utf-8 -*-
"""R11B independent pure external QA-2 probe plugin."""
from __future__ import annotations

from PyQt5 import QtWidgets

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_WORKSPACE, EXT_UI_SLOTS
from bandscope.contracts.ui import AnchorSpec, SlotContribution

PLUGIN_ID = __PLUGIN_ID__
BUTTON_NAME = __BUTTON_NAME__
BUTTON_TEXT = __BUTTON_TEXT__
ITEM_ID = PLUGIN_ID + ":denoise_button"
ACTION = __ACTION__


def _make_button(parent, ctx):
    button = QtWidgets.QPushButton(BUTTON_TEXT, parent if isinstance(parent, QtWidgets.QWidget) else None)
    button.setObjectName(BUTTON_NAME)
    button.setProperty("qa23_probe", True)

    def _on_clicked(_checked=False):
        workspace = ctx.get_service(CORE_WORKSPACE)
        receipt = workspace.open_empty_view() if ACTION == "empty" else workspace.duplicate_page()
        store = ctx.settings_store()
        history = list(store.get("receipts", []) or [])
        history.append(receipt.to_dict())
        store.set("receipts", history)

    button.clicked.connect(_on_clicked)
    return button


class ProbePlugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=ITEM_ID,
                slot_id="sidebar.right.cards",
                anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                order=15.0,
                widget_factory=_make_button,
            ),
        )
'''


def probe_source(plugin_id: str, button_name: str, button_text: str, action: str) -> str:
    return (
        _PROBE_HEADER.replace("__PLUGIN_ID__", json.dumps(plugin_id))
        .replace("__BUTTON_NAME__", json.dumps(button_name))
        .replace("__BUTTON_TEXT__", json.dumps(button_text, ensure_ascii=False))
        .replace("__ACTION__", json.dumps(action))
    )


def probe_manifest(plugin_id: str, name: str) -> dict:
    return {
        "manifest_version": 2,
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "id": plugin_id,
        "name": name,
        "version": "1.0.0",
        "entry_point": "entry:ProbePlugin",
        "description": "R11B independent QA-2 external probe (contracts only).",
        "author": "R11B-IndependentQA",
        "provides_services": [],
        "consumes_services": [
            {"service_id": "core.workspace", "version": ">=2.0,<3.0", "optional": False}
        ],
        "contributes": {"ui_slots": [f"{plugin_id}:denoise_button"]},
        "permissions": ["workspace_write"],
    }


def write_probe(root: Path, plugin_id: str, name: str, source: str) -> Path:
    directory = root / plugin_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.json").write_text(
        json.dumps(probe_manifest(plugin_id, name), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (directory / "entry.py").write_text(source, encoding="utf-8")
    return directory


def write_synthetic_4d(path: Path) -> np.ndarray:
    nx, ny, ne, nt = 4, 3, 5, 4
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(
        np.float32
    )
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    np.savez(
        str(path),
        sample=data,
        kx=np.linspace(-1.6, 1.6, nx, dtype=np.float64),
        ky=np.linspace(-2.0, 2.0, ny, dtype=np.float64),
        E=np.linspace(1.6, -1.6, ne, dtype=np.float64),
        time=np.linspace(0.0, 60.0, nt, dtype=np.float64),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return data


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def pump(app: QApplication, rounds: int = 3) -> None:
    for _ in range(max(1, int(rounds))):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def wait_until(app: QApplication, predicate, timeout: float = 20.0, poll: float = 0.03) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        pump(app, 1)
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(poll)
    pump(app, 2)
    try:
        return bool(predicate())
    except Exception:
        return False


class Checks:
    def __init__(self, name: str) -> None:
        self.name = name
        self.items = []

    def check(self, name: str, condition: bool, detail=None) -> bool:
        ok = bool(condition)
        entry = {"name": name, "passed": ok}
        if detail is not None:
            entry["detail"] = detail
        self.items.append(entry)
        if not ok:
            raise AssertionError(f"{self.name}: check failed: {name}: {detail!r}")
        return True


def read_receipts(runtime: KernelRuntime, plugin_id: str):
    instance = runtime.active_instance(plugin_id)
    if instance is None:
        return []
    store = instance.context.settings_store()
    return [dict(item) for item in (store.get("receipts", []) or [])]


def boot_scenario(app, scenario_name: str, plugin_id: str, name: str, source: str, button_name: str):
    root = OUT_ROOT / f"qa2-run-{scenario_name}-{uuid.uuid4().hex[:10]}"
    root.mkdir(parents=True, exist_ok=True)
    plugins_root = PLUGIN_ARTIFACT_ROOT / scenario_name
    if plugins_root.exists():
        shutil.rmtree(plugins_root, ignore_errors=True)
    artifact_dir = write_probe(plugins_root, plugin_id, name, source)
    data_root = root / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(root / "derived")}, ensure_ascii=False),
        encoding="utf-8",
    )
    fixture_path = root / "synthetic_4d.npz"
    fixture_data = write_synthetic_4d(fixture_path)
    runtime = KernelRuntime(data_root=data_root, external_plugin_roots=[plugins_root])
    receipt = runtime.boot()
    if not receipt.ok:
        runtime.shutdown()
        raise AssertionError(f"kernel boot failed: {receipt.to_dict()}")
    if plugin_id not in receipt.activated:
        runtime.shutdown()
        raise AssertionError(f"probe not activated: {receipt.to_dict()}")
    if receipt.quarantined:
        runtime.shutdown()
        raise AssertionError(f"unexpected quarantine: {receipt.to_dict()}")
    shell = runtime.services.lookup(CORE_SHELL)
    data = runtime.services.lookup(CORE_DATA)
    workspace = runtime.services.lookup(CORE_WORKSPACE)
    canvas = runtime.services.lookup(CORE_CANVAS)
    window = shell._ensure_window_raw()
    if window is None:
        runtime.shutdown()
        raise AssertionError("main window unavailable")
    window.resize(1320, 900)
    window.show()
    pump(app, 4)
    loaded = data.load_source(str(fixture_path), display_name="R11B 合成 4D")
    if not loaded.ok:
        runtime.shutdown()
        raise AssertionError(f"load_source failed: {getattr(loaded, 'message', loaded)}")
    source_id = loaded.source_id
    home = workspace.create_page(
        "builtin:home",
        source_id=source_id,
        title="原始主页",
        params={"frame_index": 1},
        open_view=True,
        activate=True,
    )
    if not home.ok:
        runtime.shutdown()
        raise AssertionError(f"create home failed: {home.to_dict()}")
    pump(app, 4)
    return {
        "root": root,
        "plugins_root": plugins_root,
        "artifact_dir": artifact_dir,
        "fixture_path": fixture_path,
        "fixture_data": fixture_data,
        "runtime": runtime,
        "receipt": receipt,
        "shell": shell,
        "data": data,
        "workspace": workspace,
        "canvas": canvas,
        "window": window,
        "source_id": source_id,
        "home": home,
    }


def enable_denoise(app, env: dict, checks: Checks):
    runtime = env["runtime"]
    data = env["data"]
    home = env["home"]
    den_instance = runtime.active_instance("builtin.denoise")
    checks.check("denoise_plugin_active", den_instance is not None)
    pipeline = den_instance.plugin.pipeline
    checks.check("denoise_pipeline_available", pipeline is not None)
    set_receipt = pipeline.set_pipeline(
        [
            {
                "id": "qa23-gauss",
                "label": "高斯平滑",
                "params": {"sigma_kx": 1.0, "sigma_ky": 1.0, "sigma_e": 1.0},
                "enabled": True,
            }
        ]
    )
    checks.check("denoise_set_pipeline_ok", bool(set_receipt.get("ok")), set_receipt)
    apply_receipt = pipeline.apply_async()
    checks.check("denoise_apply_async_ok", bool(apply_receipt.get("ok")), apply_receipt)
    applied = wait_until(app, lambda: pipeline.status() == "applied", timeout=30.0)
    info = pipeline.info()
    checks.check("denoise_pipeline_state_applied", applied and info.get("state") == "applied", info)
    checks.check("denoise_pipeline_active_nodes_one", int(info.get("active_node_count") or 0) == 1, info)
    result = pipeline.result_array()
    checks.check("denoise_result_available", result is not None, info)
    raw = data.capture_view_data(
        page_id=home.page_id, scope="source_raw", include_source_transforms=False
    )
    den = data.capture_view_data(
        page_id=home.page_id, scope="source_raw", include_source_transforms=True
    )
    transforms = list((den.metadata or {}).get("applied_transforms") or [])
    checks.check(
        "denoise_source_transform_applied",
        "builtin.denoise:source" in transforms,
        {"applied_transforms": transforms},
    )
    checks.check(
        "denoise_actually_changes_data",
        not np.array_equal(np.asarray(raw.array), np.asarray(den.array)),
        {
            "raw_shape": list(np.asarray(raw.array).shape),
            "denoised_shape": list(np.asarray(den.array).shape),
            "max_abs_diff": float(np.max(np.abs(np.asarray(raw.array) - np.asarray(den.array)))),
        },
    )
    return pipeline, result


def locate_ui(window, plugin_id: str, button_name: str, checks: Checks):
    item_id = f"{plugin_id}:denoise_button"
    host = window.slot_host("sidebar.right.cards")
    checks.check("slot_host_present", host is not None)
    ordered = [entry[0] for entry in host.ordered_items()]
    checks.check("denoise_anchor_in_slot", "anchor:card.denoise" in ordered, ordered)
    checks.check("probe_item_in_slot", item_id in ordered, ordered)
    checks.check(
        "probe_anchor_after_denoise_card",
        ordered.index("anchor:card.denoise") < ordered.index(item_id),
        ordered,
    )
    widgets = host.widgets_for_item(item_id)
    checks.check("probe_widget_mounted", len(widgets) == 1, len(widgets))
    button = window.findChild(QPushButton, button_name)
    checks.check("probe_button_found", button is not None)
    checks.check("probe_button_enabled", button.isEnabled())
    checks.check("probe_button_not_hidden", not button.isHidden())
    checks.check("denoise_card_mounted", len(host.widgets_for_item("anchor:card.denoise")) == 1)
    return host, item_id, button


def scenario_empty_view(app, env: dict) -> dict:
    checks = Checks("empty_view_probe")
    runtime = env["runtime"]
    workspace = env["workspace"]
    window = env["window"]
    plugin_id = PROBE_EMPTY_ID
    button_name = EMPTY_BUTTON_NAME
    detail = {"scenario": "probe1_empty_view", "checks": checks.items}
    try:
        pipeline, _denoised = enable_denoise(app, env, checks)
        host, item_id, button = locate_ui(window, plugin_id, button_name, checks)

        left_panel = window.findChild(QWidget, "workspace_left_panel")
        checks.check(
            "workspace_left_panel_found",
            left_panel is not None and left_panel.objectName() == "workspace_left_panel" and hasattr(left_panel, "page_tree"),
            None if left_panel is None else type(left_panel).__name__,
        )
        grid = window.findChild(QWidget, "view_grid")
        checks.check(
            "workspace_view_grid_found",
            grid is not None and all(hasattr(grid, attr) for attr in ("view_ids", "body_rect", "view_at", "dropEvent")),
            None if grid is None else type(grid).__name__,
        )
        page_tree = left_panel.page_tree

        drag_page = workspace.create_page(
            "builtin:home",
            source_id=env["source_id"],
            title="拖入绑定目标页",
            params={"frame_index": 2},
            open_view=False,
            activate=False,
        )
        checks.check("binding_target_page_created", bool(drag_page.ok) and bool(drag_page.page_registered), drag_page.to_dict())
        pump(app, 3)

        pages_before = [page.page_id for page in workspace.list_pages()]
        tree_before = list(page_tree.visible_page_ids())
        titles_before = list(page_tree.entry_titles())
        views_before = [view.view_id for view in workspace.list_views()]
        checks.check("home_view_bound_before_click", len(views_before) == 1, views_before)
        checks.check("drag_page_in_page_tree", drag_page.page_id in tree_before, tree_before)

        button.click()
        pump(app, 4)
        receipts = read_receipts(runtime, plugin_id)
        checks.check("empty_click_recorded_receipt", len(receipts) == 1, len(receipts))
        receipt = receipts[-1]
        checks.check("empty_receipt_ok", receipt.get("ok") is True and receipt.get("code") == "ok", receipt)
        checks.check("empty_receipt_not_page_registered", receipt.get("page_registered") is False, receipt)
        checks.check("empty_receipt_view_opened", receipt.get("view_opened") is True, receipt)
        new_view_id = receipt.get("view_id")
        checks.check("empty_receipt_has_view_id", bool(new_view_id), receipt)

        views_after = list(workspace.list_views())
        checks.check("view_count_incremented_by_one", len(views_after) == len(views_before) + 1, [v.view_id for v in views_after])
        new_view = next((view for view in views_after if view.view_id == new_view_id), None)
        checks.check("new_view_exists", new_view is not None, new_view_id)
        checks.check(
            "new_view_is_empty_slot",
            new_view.view_state == ViewState.EMPTY and new_view.page_id is None,
            {"view_state": getattr(new_view.view_state, "value", new_view.view_state), "page_id": new_view.page_id},
        )
        pages_after = [page.page_id for page in workspace.list_pages()]
        checks.check("empty_view_not_in_page_list", pages_after == pages_before, {"before": pages_before, "after": pages_after})
        tree_after = list(page_tree.visible_page_ids())
        titles_after = list(page_tree.entry_titles())
        checks.check("empty_view_not_in_page_tree", tree_after == tree_before, {"before": tree_before, "after": tree_after})
        checks.check("page_tree_titles_unchanged", titles_after == titles_before, {"before": titles_before, "after": titles_after})
        checks.check("view_id_not_a_page_id", new_view_id not in pages_after)

        grid_ids = list(grid.view_ids())
        checks.check("grid_contains_new_empty_view", new_view_id in grid_ids, grid_ids)
        guides = [
            guide
            for guide in grid.findChildren(QWidget)
            if guide.objectName() == "workspace_empty_view_slot" and getattr(guide, "view_id", None) == str(new_view_id)
        ]
        checks.check("empty_slot_guide_present", len(guides) == 1, len(guides))
        bindable = list(guides[0].bindable_page_ids())
        checks.check("guide_lists_bindable_pages", set(bindable) == set(pages_before), bindable)

        # Drag the unbound page onto the empty view cell through the real grid drop event.
        pump(app, 3)
        rect = grid.body_rect(new_view_id)
        checks.check("empty_view_body_rect_nonempty", not rect.isEmpty(), [rect.x(), rect.y(), rect.width(), rect.height()])
        pos = rect.center()
        target = grid.view_at(pos)
        checks.check("drop_target_resolves_to_empty_view", target == new_view_id, {"target": target, "pos": [pos.x(), pos.y()]})
        mime = QMimeData()
        mime.setData(PAGE_MIME, str(drag_page.page_id).encode("utf-8"))
        drop_event = QDropEvent(QPoint(pos), Qt.CopyAction | Qt.MoveAction, mime, Qt.LeftButton, Qt.NoModifier)
        grid.dropEvent(drop_event)
        pump(app, 5)
        checks.check("drop_event_accepted", drop_event.isAccepted(), {"accepted": drop_event.isAccepted(), "drop_action": int(drop_event.dropAction())})
        bound_view = next((view for view in workspace.list_views() if view.view_id == new_view_id), None)
        checks.check(
            "drag_binds_page_to_empty_view",
            bound_view is not None and bound_view.page_id == drag_page.page_id,
            None if bound_view is None else {"page_id": bound_view.page_id, "expected": drag_page.page_id},
        )
        checks.check(
            "bound_view_state_updated",
            bound_view is not None and str(getattr(bound_view.view_state, "value", bound_view.view_state)) == "bound",
            None if bound_view is None else str(getattr(bound_view.view_state, "value", bound_view.view_state)),
        )
        checks.check("binding_does_not_add_view", len(workspace.list_views()) == len(views_after), len(workspace.list_views()))
        guides_after_bind = [
            guide
            for guide in grid.findChildren(QWidget)
            if guide.objectName() == "workspace_empty_view_slot" and getattr(guide, "view_id", None) == str(new_view_id)
        ]
        checks.check("guide_removed_after_bind", guides_after_bind == [], len(guides_after_bind))

        # Fill remaining view slots up to the hard 6-view limit, then click again.
        while len(workspace.list_views()) < MAX_VIEWS:
            added = workspace.open_empty_view(activate=False)
            checks.check("fill_open_empty_view_ok", bool(added.ok), added.to_dict())
            pump(app, 1)
        checks.check("filled_to_six_views", len(workspace.list_views()) == MAX_VIEWS, len(workspace.list_views()))
        views_at_limit = [view.view_id for view in workspace.list_views()]
        pages_at_limit = [page.page_id for page in workspace.list_pages()]
        receipts_before_limit = len(read_receipts(runtime, plugin_id))
        button.click()
        pump(app, 4)
        limit_receipts = read_receipts(runtime, plugin_id)
        checks.check("limit_click_recorded_receipt", len(limit_receipts) == receipts_before_limit + 1, len(limit_receipts))
        limit_receipt = limit_receipts[-1]
        checks.check("limit_receipt_view_limit", limit_receipt.get("ok") is False and limit_receipt.get("code") == "view_limit", limit_receipt)
        checks.check("limit_receipt_no_page_registered", limit_receipt.get("page_registered") is False, limit_receipt)
        checks.check("limit_receipt_not_opened", limit_receipt.get("view_opened") is False, limit_receipt)
        checks.check(
            "limit_preserves_view_set_and_order",
            [view.view_id for view in workspace.list_views()] == views_at_limit,
            {"at_limit": views_at_limit, "after": [view.view_id for view in workspace.list_views()]},
        )
        checks.check(
            "limit_preserves_pages",
            [page.page_id for page in workspace.list_pages()] == pages_at_limit,
            {"before": pages_at_limit, "after": [page.page_id for page in workspace.list_pages()]},
        )
        home_still_bound = next((view for view in workspace.list_views() if view.view_id == env["home"].view_id), None)
        checks.check(
            "limit_preserves_existing_bindings",
            home_still_bound is not None and home_still_bound.page_id == env["home"].page_id,
            None if home_still_bound is None else home_still_bound.page_id,
        )

        # Deactivate (uninstall) the external probe: button and contribution disappear.
        deactivated = runtime.deactivate_plugin(plugin_id)
        pump(app, 4)
        env["shell"].refresh_slots()
        pump(app, 4)
        checks.check("probe_deactivate_ok", bool(deactivated))
        checks.check("button_gone_after_uninstall", window.findChildren(QPushButton, button_name) == [])
        host_after = window.slot_host("sidebar.right.cards")
        checks.check("probe_slot_widget_gone", host_after.widgets_for_item(item_id) == [])
        ordered_after = [entry[0] for entry in host_after.ordered_items()]
        checks.check("probe_slot_item_gone", item_id not in ordered_after, ordered_after)
        contributions_after = [
            str(getattr(item, "item_id", "")) for item in runtime.extensions.contributions(EXT_UI_SLOTS)
        ]
        checks.check("probe_contribution_gone", item_id not in contributions_after, contributions_after)
        checks.check("probe_instance_gone", runtime.active_instance(plugin_id) is None)
        checks.check("denoise_card_remains_after_uninstall", len(host_after.widgets_for_item("anchor:card.denoise")) == 1)
        detail["denoise_info"] = pipeline.info()
        detail["plugin_artifact_dir"] = str(env["artifact_dir"])
        detail["completed"] = True
        return detail
    except Exception as exc:  # noqa: BLE001
        detail["completed"] = False
        detail["error"] = f"{type(exc).__name__}: {exc}"
        detail["traceback"] = traceback.format_exc()
        return detail


def scenario_duplicate_view(app, env: dict) -> dict:
    checks = Checks("duplicate_view_probe")
    runtime = env["runtime"]
    workspace = env["workspace"]
    canvas = env["canvas"]
    data = env["data"]
    window = env["window"]
    plugin_id = PROBE_DUP_ID
    button_name = DUP_BUTTON_NAME
    detail = {"scenario": "probe2_duplicate_view", "checks": checks.items}
    try:
        pipeline, _denoised = enable_denoise(app, env, checks)
        host, item_id, button = locate_ui(window, plugin_id, button_name, checks)
        home = env["home"]

        orig_snap = canvas.capture_view_snapshot(home.view_id)
        checks.check("home_snapshot_ready_before_click", orig_snap is not None)

        button.click()
        pump(app, 5)
        receipts = read_receipts(runtime, plugin_id)
        checks.check("duplicate_click_recorded_receipt", len(receipts) == 1, len(receipts))
        receipt = receipts[-1]
        checks.check("duplicate_receipt_ok", receipt.get("ok") is True and receipt.get("code") == "ok", receipt)
        checks.check("duplicate_receipt_page_registered", receipt.get("page_registered") is True, receipt)
        checks.check("duplicate_receipt_view_opened", receipt.get("view_opened") is True, receipt)
        dup_page_id = receipt.get("page_id")
        dup_view_id = receipt.get("view_id")
        checks.check("duplicate_receipt_has_new_page", bool(dup_page_id) and dup_page_id != home.page_id, receipt)
        checks.check("duplicate_receipt_has_new_view", bool(dup_view_id) and dup_view_id != home.view_id, receipt)

        views = list(workspace.list_views())
        checks.check("duplicate_adds_one_view", len(views) == 2, [v.view_id for v in views])
        dup_view = next((view for view in views if view.view_id == dup_view_id), None)
        checks.check(
            "duplicate_view_bound_to_copy",
            dup_view is not None and dup_view.page_id == dup_page_id,
            None if dup_view is None else dup_view.page_id,
        )
        original_page = workspace.get_page(home.page_id)
        duplicate_page = workspace.get_page(dup_page_id)
        checks.check("duplicate_page_exists", duplicate_page is not None)
        checks.check("duplicate_kind_matches", duplicate_page.page_kind == original_page.page_kind)
        checks.check("duplicate_owner_matches", duplicate_page.owner_plugin_id == original_page.owner_plugin_id)
        checks.check(
            "duplicate_params_equal_initially",
            duplicate_page.provenance.get("params") == original_page.provenance.get("params"),
            {"original": original_page.provenance.get("params"), "duplicate": duplicate_page.provenance.get("params")},
        )
        checks.check(
            "duplicate_params_are_deep_copy",
            duplicate_page.provenance.get("params") is not original_page.provenance.get("params"),
        )
        checks.check(
            "duplicate_provenance_records_source",
            duplicate_page.provenance.get("duplicated_from") == home.page_id,
            duplicate_page.provenance.get("duplicated_from"),
        )

        # Shared read-only source input.
        raw_orig = data.capture_view_data(
            page_id=home.page_id, scope="source_raw", include_source_transforms=False
        )
        raw_dup = data.capture_view_data(
            page_id=dup_page_id, scope="source_raw", include_source_transforms=False
        )
        checks.check(
            "shared_input_equal_source_and_generation",
            raw_orig.source_id == raw_dup.source_id == env["source_id"]
            and raw_orig.data_generation == raw_dup.data_generation,
            {
                "orig": [raw_orig.source_id, raw_orig.data_generation],
                "dup": [raw_dup.source_id, raw_dup.data_generation],
            },
        )
        checks.check(
            "shared_input_both_readonly",
            not raw_orig.array.flags.writeable and not raw_dup.array.flags.writeable,
            {"orig_writeable": bool(raw_orig.array.flags.writeable), "dup_writeable": bool(raw_dup.array.flags.writeable)},
        )
        checks.check(
            "shared_input_same_backing_memory",
            bool(np.shares_memory(raw_orig.array, raw_dup.array)),
        )

        # Independent colormap and display style on the duplicate.
        display_svc = runtime.services.lookup("builtin.display_controls.state")
        checks.check("display_controls_state_service_available", display_svc is not None)
        orig_cmap_before = display_svc.colormap(home.page_id)
        orig_style_before = copy.deepcopy(display_svc.display_style(home.page_id))
        dup_style = {
            "display_mode": "independent",
            "levels": (10.0, 40.0, 90.0),
            "opacity_mode": "线性",
            "colormap_range": (0.0, 1.0),
            "normalization": {"mode": "full"},
            "opacity": {"points": [[0.0, 0.0], [1.0, 1.0]], "interpolation": "linear"},
        }
        updated = workspace.update_page_params(
            dup_page_id,
            {"frame_index": 2, "colormap": "viridis", "display_style": dup_style},
            recompute=True,
        )
        checks.check("duplicate_params_update_ok", bool(updated.ok), updated.to_dict())
        applied_display = wait_until(
            app, lambda: display_svc.colormap(dup_page_id) == "viridis", timeout=5.0
        )
        pump(app, 4)
        checks.check("duplicate_colormap_applied", applied_display, display_svc.colormap(dup_page_id))
        checks.check(
            "original_page_params_unchanged",
            workspace.get_page(home.page_id).provenance.get("params") == {
                "frame_index": 1,
            },
            workspace.get_page(home.page_id).provenance.get("params"),
        )
        checks.check(
            "duplicate_page_params_updated",
            workspace.get_page(dup_page_id).provenance["params"].get("frame_index") == 2
            and workspace.get_page(dup_page_id).provenance["params"].get("colormap") == "viridis",
            workspace.get_page(dup_page_id).provenance["params"],
        )
        checks.check(
            "original_colormap_not_leaked",
            display_svc.colormap(home.page_id) == orig_cmap_before,
            {"before": orig_cmap_before, "after": display_svc.colormap(home.page_id)},
        )
        checks.check(
            "original_display_style_not_leaked",
            display_svc.display_style(home.page_id) == orig_style_before,
            {"before": orig_style_before, "after": display_svc.display_style(home.page_id)},
        )
        dup_display_style = display_svc.display_style(dup_page_id)
        checks.check(
            "duplicate_display_style_applied",
            tuple(dup_display_style.get("levels", ())) == (10.0, 40.0, 90.0),
            dup_display_style,
        )

        # Reverse direction: changing original colormap does not leak to duplicate.
        reverse = workspace.update_page_params(home.page_id, {"colormap": "plasma"}, recompute=True)
        checks.check("original_colormap_update_ok", bool(reverse.ok), reverse.to_dict())
        pumped = wait_until(app, lambda: display_svc.colormap(home.page_id) == "plasma", timeout=5.0)
        pump(app, 4)
        checks.check("original_colormap_changed", pumped, display_svc.colormap(home.page_id))
        checks.check("duplicate_colormap_still_viridis", display_svc.colormap(dup_page_id) == "viridis", display_svc.colormap(dup_page_id))

        # Rendered snapshots use independent frames and the shared denoised source.
        result = np.asarray(pipeline.result_array())
        checks.check(
            "denoised_result_shape_matches_source",
            tuple(result.shape) == tuple(env["fixture_data"].shape),
            {"result": list(result.shape), "source": list(env["fixture_data"].shape)},
        )
        expected_orig = result[..., 1]
        expected_dup = result[..., 2]
        snap_ready = wait_until(
            app,
            lambda: canvas.capture_view_snapshot(home.view_id) is not None
            and canvas.capture_view_snapshot(dup_view_id) is not None
            and np.asarray(canvas.capture_view_snapshot(home.view_id).array).shape == expected_orig.shape
            and np.allclose(np.asarray(canvas.capture_view_snapshot(home.view_id).array), expected_orig, atol=1e-4)
            and np.allclose(np.asarray(canvas.capture_view_snapshot(dup_view_id).array), expected_dup, atol=1e-4),
            timeout=10.0,
        )
        orig_snapshot = canvas.capture_view_snapshot(home.view_id)
        dup_snapshot = canvas.capture_view_snapshot(dup_view_id)
        checks.check("both_view_snapshots_ready", orig_snapshot is not None and dup_snapshot is not None)
        checks.check(
            "original_snapshot_uses_original_frame",
            orig_snapshot is not None
            and tuple(np.asarray(orig_snapshot.array).shape) == tuple(expected_orig.shape)
            and np.allclose(np.asarray(orig_snapshot.array), expected_orig, atol=1e-4),
            None
            if orig_snapshot is None
            else {
                "shape": list(np.asarray(orig_snapshot.array).shape),
                "expected_shape": list(expected_orig.shape),
                "max_abs_diff": float(np.max(np.abs(np.asarray(orig_snapshot.array) - expected_orig)))
                if tuple(np.asarray(orig_snapshot.array).shape) == tuple(expected_orig.shape)
                else None,
            },
        )
        checks.check(
            "duplicate_snapshot_uses_duplicate_frame",
            dup_snapshot is not None
            and tuple(np.asarray(dup_snapshot.array).shape) == tuple(expected_dup.shape)
            and np.allclose(np.asarray(dup_snapshot.array), expected_dup, atol=1e-4),
            None
            if dup_snapshot is None
            else {
                "shape": list(np.asarray(dup_snapshot.array).shape),
                "expected_shape": list(expected_dup.shape),
                "max_abs_diff": float(np.max(np.abs(np.asarray(dup_snapshot.array) - expected_dup)))
                if tuple(np.asarray(dup_snapshot.array).shape) == tuple(expected_dup.shape)
                else None,
            },
        )
        checks.check(
            "view_snapshots_differ_between_original_and_duplicate",
            orig_snapshot is not None
            and dup_snapshot is not None
            and not np.array_equal(np.asarray(orig_snapshot.array), np.asarray(dup_snapshot.array)),
        )

        # Full 6-view policy for duplicate: copy is registered but no view is opened.
        while len(workspace.list_views()) < MAX_VIEWS:
            added = workspace.open_empty_view(activate=False)
            checks.check("duplicate_fill_open_empty_view_ok", bool(added.ok), added.to_dict())
            pump(app, 1)
        activated = workspace.activate_view(home.view_id)
        checks.check("focus_home_before_limit_click", bool(activated.ok), activated.to_dict())
        pump(app, 3)
        checks.check("six_views_before_limit_click", len(workspace.list_views()) == MAX_VIEWS)
        views_at_limit = [view.view_id for view in workspace.list_views()]
        pages_at_limit = [page.page_id for page in workspace.list_pages()]
        receipts_before_limit = len(read_receipts(runtime, plugin_id))
        button.click()
        pump(app, 5)
        limit_receipts = read_receipts(runtime, plugin_id)
        checks.check("duplicate_limit_click_recorded", len(limit_receipts) == receipts_before_limit + 1, len(limit_receipts))
        limit_receipt = limit_receipts[-1]
        checks.check(
            "duplicate_limit_receipt_view_limit",
            limit_receipt.get("ok") is False and limit_receipt.get("code") == "view_limit",
            limit_receipt,
        )
        checks.check("duplicate_limit_still_registers_page", limit_receipt.get("page_registered") is True, limit_receipt)
        checks.check("duplicate_limit_view_not_opened", limit_receipt.get("view_opened") is False, limit_receipt)
        limit_page_id = limit_receipt.get("page_id")
        checks.check(
            "duplicate_limit_page_exists",
            bool(limit_page_id)
            and limit_page_id not in pages_at_limit
            and workspace.get_page(limit_page_id) is not None,
            limit_page_id,
        )
        pages_after_limit = [page.page_id for page in workspace.list_pages()]
        checks.check(
            "duplicate_limit_page_list_appends_copy",
            pages_after_limit == pages_at_limit + [limit_page_id],
            {"before": pages_at_limit, "after": pages_after_limit},
        )
        checks.check(
            "duplicate_limit_view_set_unchanged",
            [view.view_id for view in workspace.list_views()] == views_at_limit,
            {"before": views_at_limit, "after": [view.view_id for view in workspace.list_views()]},
        )
        active = workspace.active_view()
        checks.check(
            "duplicate_limit_preserves_focus",
            active is not None and active.view_id == home.view_id,
            None if active is None else active.view_id,
        )

        deactivated = runtime.deactivate_plugin(plugin_id)
        pump(app, 4)
        env["shell"].refresh_slots()
        pump(app, 4)
        checks.check("duplicate_probe_deactivate_ok", bool(deactivated))
        checks.check("duplicate_button_gone_after_uninstall", window.findChildren(QPushButton, button_name) == [])
        host_after = window.slot_host("sidebar.right.cards")
        checks.check("duplicate_probe_slot_widget_gone", host_after.widgets_for_item(item_id) == [])
        checks.check("duplicate_probe_instance_gone", runtime.active_instance(plugin_id) is None)
        checks.check("duplicate_denoise_card_remains", len(host_after.widgets_for_item("anchor:card.denoise")) == 1)
        detail["denoise_info"] = pipeline.info()
        detail["plugin_artifact_dir"] = str(env["artifact_dir"])
        detail["completed"] = True
        return detail
    except Exception as exc:  # noqa: BLE001
        detail["completed"] = False
        detail["error"] = f"{type(exc).__name__}: {exc}"
        detail["traceback"] = traceback.format_exc()
        return detail


def run_case(app, scenario_name, plugin_id, name, source, button_name, runner) -> dict:
    env = None
    try:
        env = boot_scenario(app, scenario_name, plugin_id, name, source, button_name)
        result = runner(app, env)
        result["plugin_artifact_dir"] = str(env["artifact_dir"])
        result["plugin_manifest"] = str(env["artifact_dir"] / "plugin.json")
        result["plugin_entry"] = str(env["artifact_dir"] / "entry.py")
        return result
    except Exception as exc:  # noqa: BLE001
        return {
            "scenario": scenario_name,
            "completed": False,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
            "checks": [],
        }
    finally:
        if env is not None:
            try:
                env["runtime"].shutdown()
            except Exception:
                pass
            pump(app, 5)
        if env is not None:
            shutil.rmtree(env["root"], ignore_errors=True)
        pump(app, 3)


def main() -> int:
    app = ensure_app()
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    PLUGIN_ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
    empty_source = probe_source(PROBE_EMPTY_ID, EMPTY_BUTTON_NAME, "新增空白视图", "empty")
    dup_source = probe_source(PROBE_DUP_ID, DUP_BUTTON_NAME, "复制当前视图", "duplicate")
    results = {
        "qt_platform": os.environ.get("QT_QPA_PLATFORM"),
        "max_views": MAX_VIEWS,
        "scenarios": {},
    }
    results["scenarios"]["probe1_empty_view"] = run_case(
        app, "empty", PROBE_EMPTY_ID, "R11B 空白视图外部探针", empty_source, EMPTY_BUTTON_NAME, scenario_empty_view
    )
    results["scenarios"]["probe2_duplicate_view"] = run_case(
        app, "duplicate", PROBE_DUP_ID, "R11B 复制视图外部探针", dup_source, DUP_BUTTON_NAME, scenario_duplicate_view
    )
    results["passed"] = all(
        bool(item.get("completed")) and all(check.get("passed") for check in item.get("checks", []))
        for item in results["scenarios"].values()
    )
    REPORT_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "passed": results["passed"],
        "report": str(REPORT_PATH),
        "scenarios": {
            key: {
                "completed": value.get("completed"),
                "checks_passed": len(value.get("checks", [])),
                "error": value.get("error"),
            }
            for key, value in results["scenarios"].items()
        },
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if results["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
