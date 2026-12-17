# -*- coding: utf-8 -*-
"""R11D：真实模型产出的两个外部插件的 QA-2 探针验收（基于可观察效果，不依赖插件自埋回执）。

按钮按「槽位贡献项 + 需求规定的按钮文案」定位，不依赖模型自选的 objectName
（同一提示词的不同次产出 objectName 各不相同，按钮文案则由需求规定）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts" / "validation" / "qa_wave6" / "qa23"))

import numpy as np  # noqa: E402
from PyQt5.QtCore import QMimeData, QPoint, Qt  # noqa: E402
from PyQt5.QtGui import QDropEvent  # noqa: E402
from PyQt5.QtWidgets import QPushButton, QWidget  # noqa: E402

import run_qa2_external as probe  # noqa: E402
from bandscope.builtin.workspace.view_grid import PAGE_MIME  # noqa: E402
from bandscope.contracts.services import (  # noqa: E402
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    MAX_VIEWS,
    ViewState,
)
from bandscope.kernel.lifecycle import KernelRuntime  # noqa: E402

CASES = {
    "empty": {
        "plugin_id": "qa23.model_empty_view",
        "button_label": "新增空白视图",
        "project": REPO_ROOT / ".local/outputs/wave6-b/live/qa2-empty/data/plugin-data/builtin.agent/projects/qa23.model_empty_view",
    },
    "duplicate": {
        "plugin_id": "qa23.model_duplicate_view",
        "button_label": "复制当前视图",
        "project": REPO_ROOT / ".local/outputs/wave6-b/live/qa2-duplicate/data/plugin-data/builtin.agent/projects/qa23.model_duplicate_view",
    },
}


class Checks:
    def __init__(self, name):
        self.name = name
        self.items = []

    def check(self, label, condition, detail=None):
        self.items.append({"name": label, "passed": bool(condition), "detail": detail})
        return bool(condition)

    def summary(self):
        failed = [item for item in self.items if not item["passed"]]
        return {"case": self.name, "total": len(self.items), "failed": len(failed),
                "failures": failed, "checks": self.items}


def find_item_buttons(host, item_id, label):
    """定位插件在槽位里贡献的按钮：按贡献项 + 需求规定的文案，不看 objectName。"""
    found = []
    seen = set()
    for widget in host.widgets_for_item(item_id):
        for candidate in [widget] + list(widget.findChildren(QPushButton)):
            if not isinstance(candidate, QPushButton):
                continue
            if candidate.text().strip() != label:
                continue
            if id(candidate) in seen:
                continue
            seen.add(id(candidate))
            found.append(candidate)
    return found


def run_case(app, key):
    info = CASES[key]
    plugin_id = info["plugin_id"]
    checks = Checks("model_" + key)
    root = probe.OUT_ROOT / ("qa2-model-" + key + "-" + uuid.uuid4().hex[:8])
    root.mkdir(parents=True, exist_ok=True)
    plugins_root = root / "plugins"
    shutil.copytree(info["project"], plugins_root / plugin_id)
    data_root = root / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(root / "derived")}, ensure_ascii=False), encoding="utf-8")
    fixture = root / "synthetic_4d.npz"
    probe.write_synthetic_4d(fixture)
    runtime = KernelRuntime(data_root=data_root, external_plugin_roots=[plugins_root])
    receipt = runtime.boot()
    checks.check("kernel_boot_ok", bool(receipt.ok), receipt.to_dict())
    checks.check("plugin_activated", plugin_id in receipt.activated, receipt.to_dict())
    if not receipt.ok or plugin_id not in receipt.activated:
        runtime.shutdown()
        return checks.summary()
    shell = runtime.services.lookup(CORE_SHELL)
    data = runtime.services.lookup(CORE_DATA)
    workspace = runtime.services.lookup(CORE_WORKSPACE)
    window = shell._ensure_window_raw()
    window.resize(1320, 900)
    window.show()
    probe.pump(app, 4)
    loaded = data.load_source(str(fixture), display_name="R11D 合成 4D")
    checks.check("load_source_ok", bool(loaded.ok))
    home = workspace.create_page("builtin:home", source_id=loaded.source_id, title="原始主页",
                                 params={"frame_index": 1}, open_view=True, activate=True)
    checks.check("home_created", bool(home.ok))
    probe.pump(app, 4)
    denoise = runtime.active_instance("builtin.denoise")
    checks.check("denoise_plugin_active", denoise is not None)
    pipeline = denoise.plugin.pipeline
    set_receipt = pipeline.set_pipeline([{
        "id": "qa23-gauss", "label": "高斯平滑",
        "params": {"sigma_kx": 1.0, "sigma_ky": 1.0, "sigma_e": 1.0}, "enabled": True,
    }])
    checks.check("denoise_set_pipeline_ok", bool(set_receipt.get("ok")), set_receipt)
    apply_receipt = pipeline.apply_async()
    checks.check("denoise_apply_ok", bool(apply_receipt.get("ok")), apply_receipt)
    applied = probe.wait_until(app, lambda: pipeline.status() == "applied", timeout=30.0)
    checks.check("denoise_applied", applied)
    host = window.slot_host("sidebar.right.cards")
    ordered = [entry[0] for entry in host.ordered_items()]
    item_ids = [item for item in ordered if item.startswith(plugin_id + ":")]
    checks.check("plugin_item_in_slot", bool(item_ids), ordered)
    item_id = item_ids[0] if item_ids else ""
    checks.check(
        "anchored_after_denoise_card",
        "anchor:card.denoise" in ordered and item_id in ordered
        and ordered.index("anchor:card.denoise") < ordered.index(item_id),
        ordered,
    )
    buttons = find_item_buttons(host, item_id, info["button_label"])
    checks.check(
        "button_found",
        len(buttons) == 1,
        {
            "item_id": item_id,
            "label": info["button_label"],
            "count": len(buttons),
            "object_names": [item.objectName() for item in buttons],
        },
    )
    button = buttons[0] if buttons else None
    if button is None:
        runtime.shutdown()
        return checks.summary()
    grid = window.findChild(QWidget, "view_grid")
    left_panel = window.findChild(QWidget, "workspace_left_panel")
    drag_page = None
    if key == "empty":
        checks.check("view_grid_found", grid is not None and all(
            hasattr(grid, attr) for attr in ("view_ids", "body_rect", "view_at", "dropEvent")))
        checks.check("left_panel_found", left_panel is not None and hasattr(left_panel, "page_tree"))
        drag_page = workspace.create_page("builtin:home", source_id=loaded.source_id, title="拖入绑定目标页",
                                          params={"frame_index": 2}, open_view=False, activate=False)
        checks.check("binding_target_page_created", bool(drag_page.ok) and bool(drag_page.page_registered),
                     drag_page.to_dict())
        probe.pump(app, 3)
    views_before = [view.view_id for view in workspace.list_views()]
    pages_before = [page.page_id for page in workspace.list_pages()]
    button.click()
    probe.pump(app, 4)
    views_after = list(workspace.list_views())
    pages_after = list(workspace.list_pages())
    new_view = next((view for view in views_after if view.view_id not in views_before), None)
    if key == "empty":
        checks.check("view_added", len(views_after) == len(views_before) + 1,
                     [view.view_id for view in views_after])
        checks.check(
            "new_view_is_empty_slot",
            new_view is not None and new_view.view_state == ViewState.EMPTY and new_view.page_id is None,
            None if new_view is None else {
                "view_state": str(getattr(new_view.view_state, "value", new_view.view_state)),
                "page_id": new_view.page_id,
            },
        )
        checks.check("pages_unchanged", [page.page_id for page in pages_after] == pages_before)
        if new_view is not None and grid is not None and drag_page is not None:
            new_view_id = new_view.view_id
            checks.check("grid_contains_new_empty_view", str(new_view_id) in [str(v) for v in grid.view_ids()])
            rect = grid.body_rect(new_view_id)
            checks.check("empty_view_body_rect_nonempty", not rect.isEmpty(),
                         [rect.x(), rect.y(), rect.width(), rect.height()])
            pos = rect.center()
            target = grid.view_at(pos)
            checks.check("drop_target_resolves_to_empty_view", str(target) == str(new_view_id),
                         {"target": str(target), "expected": str(new_view_id)})
            mime = QMimeData()
            mime.setData(PAGE_MIME, str(drag_page.page_id).encode("utf-8"))
            drop_event = QDropEvent(QPoint(pos), Qt.CopyAction | Qt.MoveAction, mime,
                                    Qt.LeftButton, Qt.NoModifier)
            grid.dropEvent(drop_event)
            probe.pump(app, 5)
            checks.check("drop_event_accepted", drop_event.isAccepted(),
                         {"accepted": drop_event.isAccepted(), "drop_action": int(drop_event.dropAction())})
            bound = next((view for view in workspace.list_views() if str(view.view_id) == str(new_view_id)), None)
            checks.check(
                "drag_binds_page_to_empty_view",
                bound is not None and str(bound.page_id) == str(drag_page.page_id),
                None if bound is None else {"page_id": str(bound.page_id), "expected": str(drag_page.page_id)},
            )
            checks.check(
                "bound_view_state_updated",
                bound is not None and str(getattr(bound.view_state, "value", bound.view_state)) == "bound",
                None if bound is None else str(getattr(bound.view_state, "value", bound.view_state)),
            )
            checks.check("binding_does_not_add_view", len(workspace.list_views()) == len(views_after))
            guides = [
                guide for guide in grid.findChildren(QWidget)
                if guide.objectName() == "workspace_empty_view_slot"
                and str(getattr(guide, "view_id", "")) == str(new_view_id)
            ]
            checks.check("guide_removed_after_bind", guides == [], len(guides))
    else:
        checks.check("page_added", len(pages_after) == len(pages_before) + 1)
        checks.check("view_added", len(views_after) == len(views_before) + 1)
        new_page = next((page for page in pages_after if page.page_id not in pages_before), None)
        checks.check(
            "new_view_bound_to_new_page",
            new_view is not None and new_page is not None
            and str(new_view.page_id) == str(new_page.page_id),
            None if new_view is None else {"view_page": str(new_view.page_id),
                                          "new_page": str(getattr(new_page, "page_id", ""))},
        )
        if new_page is not None:
            try:
                left = data.capture_view_data(page_id=home.page_id, scope="source_raw",
                                              include_source_transforms=False)
                right = data.capture_view_data(page_id=new_page.page_id, scope="source_raw",
                                               include_source_transforms=False)
                checks.check(
                    "shared_input",
                    left.source_id == right.source_id
                    and np.shares_memory(np.asarray(left.array), np.asarray(right.array)),
                    {"source_id": [str(left.source_id), str(right.source_id)]},
                )
            except Exception as exc:  # noqa: BLE001
                checks.check("shared_input", False, f"{type(exc).__name__}: {exc}")
    while len(workspace.list_views()) < MAX_VIEWS:
        workspace.open_empty_view(activate=False)
        probe.pump(app, 1)
    views_at_limit = [view.view_id for view in workspace.list_views()]
    pages_at_limit = [page.page_id for page in workspace.list_pages()]
    button.click()
    probe.pump(app, 4)
    views_limit = [view.view_id for view in workspace.list_views()]
    pages_limit = [page.page_id for page in workspace.list_pages()]
    checks.check("limit_preserves_views", views_limit == views_at_limit,
                 {"before": views_at_limit, "after": views_limit})
    if key == "empty":
        checks.check("limit_preserves_pages", pages_limit == pages_at_limit)
    else:
        checks.check("limit_registers_page_without_view",
                     len(pages_limit) == len(pages_at_limit) + 1,
                     {"before": len(pages_at_limit), "after": len(pages_limit)})
    deactivated = runtime.deactivate_plugin(plugin_id)
    probe.pump(app, 4)
    shell.refresh_slots()
    probe.pump(app, 4)
    checks.check("deactivate_ok", bool(deactivated))
    remaining_buttons = [
        item for item in window.findChildren(QPushButton)
        if item.text().strip() == info["button_label"]
    ]
    checks.check("button_gone", remaining_buttons == [],
                 [item.objectName() for item in remaining_buttons])
    host_after = window.slot_host("sidebar.right.cards")
    checks.check("slot_item_gone", item_id not in [entry[0] for entry in host_after.ordered_items()])
    checks.check("instance_gone", runtime.active_instance(plugin_id) is None)
    checks.check("denoise_card_remains", len(host_after.widgets_for_item("anchor:card.denoise")) == 1)
    runtime.shutdown()
    return checks.summary()


def main() -> int:
    app = probe.ensure_app()
    results = {key: run_case(app, key) for key in ("empty", "duplicate")}
    report = probe.OUT_ROOT / "qa2-model-report.json"
    report.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for key, data in results.items():
        print(key, "| total:", data["total"], "| failed:", data["failed"])
        for item in data["failures"]:
            print("   FAIL", item["name"], "->", json.dumps(item.get("detail"), ensure_ascii=False)[:300])
    print("report:", report)
    return 0 if all(data["failed"] == 0 for data in results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
