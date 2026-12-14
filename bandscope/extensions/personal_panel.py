"""个人插件面板：修订、默认版本、启用状态、差异，以及单独升级流程的算法绑定。

面板只调用 PersonalLibrary 和流程声明的公开辅助函数，不经过 PluginManager 或
PluginStore：这里的条目是带不可变修订的声明，正式插件的安装、加载与清理规则保持独立。
升级会新建一个草稿修订，展示差异并重新做静态检查，通过后才发布为默认版本；旧修订不改动，
随时可以用「设为默认版本」回退。
"""
from __future__ import annotations

import json

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView, QComboBox, QGridLayout, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from bandscope.agent.flows import FlowError, check_flow, upgrade_binding as bind_default
from bandscope.agent.personal import USABLE, LibraryError, library_root
from bandscope.app.agent_flows import resolve_action
from bandscope.ui import theme
from bandscope.ui.agent_common import _note
from bandscope.ui.agent_flow_dialog import FlowRunDialog, flow_error_text, flow_problem_text, library_reason

COLUMNS = (("标识", 170), ("类型", 70), ("名称", 190), ("默认版本", 80), ("启用", 60), ("修订", 60))
REVISION_COLUMNS = (("版本", 70), ("状态", 80), ("启用", 60), ("创建", 190))
STATE_TEXT = {"draft": "草案", "usable": "可用"}


def library_of(window):
    """宿主窗口上的个人库实例；面板不自己创建另一份。"""
    return getattr(window, "__dict__", {}).get("_personal_library")


def _short(value, limit=120) -> str:
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            text = str(value)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def diff_text(diff) -> str:
    """把 library.diff 的结果逐字段、逐步骤展开，先写从哪个版本改到哪个版本。"""
    before = diff.get("from") or {}
    after = diff.get("to") or {}
    lines = [f"{diff.get('plugin_id', '')}：v{before.get('version', '?')} → v{after.get('version', '?')}"]
    for change in diff.get("changes") or ():
        field = str(change.get("field", ""))
        if field == "source":
            lines.append("source：")
            lines.extend("  " + str(line) for line in change.get("detail") or ())
            continue
        if field == "steps":
            lines.append("步骤：")
            for item in change.get("detail") or ():
                kind, step = item.get("change"), item.get("step")
                if kind == "added":
                    lines.append(f"  + {step}：{item.get('action')}")
                elif kind == "removed":
                    lines.append(f"  - {step}")
                else:
                    text = f"  ~ {step}：{item.get('from')} → {item.get('to')}"
                    if item.get("args_changed"):
                        text += "（参数也有变化）"
                    lines.append(text)
            continue
        lines.append(f"{field}：{_short(change.get('from'))} → {_short(change.get('to'))}")
    return "\n".join(lines)


class PersonalPanel(QWidget):
    """个人插件库的表格、修订操作与升级入口。"""

    def __init__(self, owner=None, *, window=None, library=None):
        super().__init__(owner if isinstance(owner, QWidget) else None)
        self.owner = owner
        self.host = window
        self.library = library if library is not None else library_of(window)
        self.confirm = None
        self.message = ""
        self.last_diff = ""
        self._run_dialog = None
        self._build()
        self.refresh()

    # ------------------------------------------------------------------ 布局

    def _button(self, text, kind, slot):
        maker = getattr(self.owner, "_button", None)
        if callable(maker):
            return maker(text, kind, slot)
        button = QPushButton(text, self)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumHeight(32)
        theme.style_push_button(button, kind)
        button.clicked.connect(slot)
        return button

    def _build(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(8)

        self.location = QLabel("", self)
        self.location.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.location.setWordWrap(True)
        self.location.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        layout.addWidget(self.location)
        layout.addWidget(_note("个人库只保存流程与算法的声明和修订，不保存实验数据、路径或授权。"
                               "停用、改默认版本与删除都会立即生效；重启后按清单恢复。"))

        self.entries_table = self._table(COLUMNS)
        self.entries_table.itemSelectionChanged.connect(self._entry_changed)
        layout.addWidget(self.entries_table, 2)

        self.revisions = self._table(REVISION_COLUMNS)
        self.revisions.setMaximumHeight(140)
        self.revisions.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.revisions, 1)

        diff_row = QHBoxLayout()
        diff_row.setSpacing(8)
        diff_row.addWidget(QLabel("差异"))
        self.diff_from = QComboBox(self)
        self.diff_from.setMinimumWidth(80)
        self.diff_from.currentIndexChanged.connect(self._update_buttons)
        self.diff_to = QComboBox(self)
        self.diff_to.setMinimumWidth(80)
        self.diff_to.currentIndexChanged.connect(self._update_buttons)
        diff_row.addWidget(self.diff_from)
        diff_row.addWidget(QLabel("→"))
        diff_row.addWidget(self.diff_to)
        self.btn_diff = self._button("显示差异", "secondary", self.on_diff)
        diff_row.addWidget(self.btn_diff)
        diff_row.addStretch(1)
        layout.addLayout(diff_row)

        self.diff_view = QPlainTextEdit(self)
        self.diff_view.setReadOnly(True)
        self.diff_view.setFixedHeight(96)
        self.diff_view.setStyleSheet(f"font-family: {theme.FONT_MONO}; font-size: 11px;")
        layout.addWidget(self.diff_view)

        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.status)

        self.buttons = QWidget(self)
        grid = QGridLayout(self.buttons)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        self.btn_refresh = self._button("刷新", "secondary", self._reload)
        self.btn_toggle = self._button("启用 / 停用", "secondary", self.on_toggle)
        self.btn_default = self._button("设为默认版本", "secondary", self.on_default)
        self.btn_upgrade = self._button("升级绑定…", "secondary", self.on_upgrade)
        self.btn_delete = self._button("删除修订", "danger", self.on_delete)
        self.btn_run = self._button("运行…", "primary", self.on_run)
        for index, button in enumerate((self.btn_refresh, self.btn_toggle, self.btn_default,
                                        self.btn_upgrade, self.btn_delete, self.btn_run)):
            grid.addWidget(button, index // 3, index % 3)
        layout.addWidget(self.buttons)

    def _table(self, columns):
        table = QTableWidget(0, len(columns), self)
        table.setHorizontalHeaderLabels([name for name, _width in columns])
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        header = table.horizontalHeader()
        for index, (_name, width) in enumerate(columns):
            if index == 2:
                header.setSectionResizeMode(index, QHeaderView.Stretch)
                continue
            header.setSectionResizeMode(index, QHeaderView.Fixed)
            table.setColumnWidth(index, width)
        return table

    # ------------------------------------------------------------------ 刷新

    def _reload(self, *_args):
        """刷新按钮：沿用当前选中项重新读一遍清单。"""
        self.refresh()

    def refresh(self, select=None):
        """Read the manifest again; the selected entry stays selected by identifier."""
        previous = select if select is not None else self.selected_id()
        self.entries_table.blockSignals(True)
        self.entries_table.setRowCount(0)
        entries = []
        if self.library is None:
            self.location.setText(f"个人插件库：未接入（默认位置 {library_root()}）")
            self._report("此窗口没有可用的个人插件库，暂时不能保存或运行个人插件。", error=True)
        else:
            self.location.setText(f"个人插件库：{self.library.root}")
            try:
                entries = list(self.library.entries())
            except LibraryError as exc:
                entries = []
                self._report("无法读取个人插件库：" + library_reason(exc), error=True)
        self.entries_table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            default = entry.default_version
            cells = (entry.plugin_id, "流程" if entry.kind == "flow" else "算法", entry.name,
                     f"v{default}" if default is not None else "—",
                     "启用" if entry.enabled else "停用", str(len(entry.revisions)))
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(Qt.UserRole, entry.plugin_id)
                self.entries_table.setItem(row, column, item)
        self.entries_table.blockSignals(False)
        if previous is not None:
            for row in range(self.entries_table.rowCount()):
                if self.entries_table.item(row, 0).data(Qt.UserRole) == previous:
                    self.entries_table.selectRow(row)
                    break
        elif self.entries_table.rowCount():
            # Show the first entry's revisions right away instead of an empty detail table.
            self.entries_table.selectRow(0)
        self._entry_changed()

    def _entry_changed(self):
        self._fill_revisions()
        self._update_buttons()

    def _fill_revisions(self):
        entry = self.selected_entry()
        previous = self.selected_revision()
        keep = previous.version if previous is not None else None
        self.revisions.blockSignals(True)
        self.revisions.setRowCount(0)
        revisions = sorted(entry.revisions, key=lambda item: item.version) if entry is not None else []
        self.revisions.setRowCount(len(revisions))
        for row, revision in enumerate(revisions):
            cells = (f"v{revision.version}", STATE_TEXT.get(revision.state, revision.state),
                     "启用" if revision.enabled else "停用", revision.created or "—")
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(Qt.UserRole, revision.version)
                self.revisions.setItem(row, column, item)
        if keep is None and entry is not None:
            keep = entry.default_version
        for row, revision in enumerate(revisions):
            if revision.version == keep:
                self.revisions.selectRow(row)
                break
        self.revisions.blockSignals(False)
        self._fill_diff_boxes(entry, revisions)

    def _fill_diff_boxes(self, entry, revisions):
        versions = [revision.version for revision in revisions]
        chosen = (self.diff_from.currentData(), self.diff_to.currentData())
        for box, keep in ((self.diff_from, chosen[0]), (self.diff_to, chosen[1])):
            box.blockSignals(True)
            box.clear()
            for version in versions:
                box.addItem(f"v{version}", version)
            index = box.findData(keep)
            box.setCurrentIndex(index if index >= 0 else box.count() - 1)
            box.blockSignals(False)
        if entry is not None and entry.default_version in versions:
            index = self.diff_to.findData(entry.default_version)
            if index >= 0:
                for box, target in ((self.diff_to, index), (self.diff_from, max(0, index - 1))):
                    box.blockSignals(True)
                    box.setCurrentIndex(target)
                    box.blockSignals(False)
        elif len(versions) >= 2:
            self.diff_from.blockSignals(True)
            self.diff_from.setCurrentIndex(max(0, self.diff_from.count() - 2))
            self.diff_from.blockSignals(False)

    # ------------------------------------------------------------------ 选择

    def selected_id(self):
        row = self.entries_table.currentRow()
        item = self.entries_table.item(row, 0) if row >= 0 else None
        return item.data(Qt.UserRole) if item is not None else None

    def selected_entry(self):
        plugin_id = self.selected_id()
        if plugin_id is None or self.library is None:
            return None
        try:
            return self.library.entry(plugin_id)
        except LibraryError:
            return None

    def selected_revision(self):
        entry = self.selected_entry()
        row = self.revisions.currentRow()
        item = self.revisions.item(row, 0) if row >= 0 else None
        version = item.data(Qt.UserRole) if item is not None else None
        if entry is None or version is None or self.library is None:
            return None
        try:
            return self.library.revision(entry.plugin_id, version)
        except LibraryError:
            return None

    def _update_buttons(self, *_args):
        entry = self.selected_entry()
        revision = self.selected_revision()
        has_library = self.library is not None
        self.btn_refresh.setEnabled(True)
        self.btn_toggle.setEnabled(has_library and entry is not None)
        self.btn_toggle.setText("停用" if entry is not None and entry.enabled else
                                ("启用" if entry is not None else "启用 / 停用"))
        usable = bool(revision is not None and revision.state == USABLE and revision.enabled
                      and entry is not None and revision.version != entry.default_version)
        self.btn_default.setEnabled(has_library and usable)
        self.btn_default.setToolTip("" if usable else "只有可用且启用的修订才能设为默认版本")
        self.btn_delete.setEnabled(has_library and revision is not None)
        self.btn_diff.setEnabled(bool(self.diff_from.count() and self.diff_to.count()
                                      and self.diff_from.currentData() != self.diff_to.currentData()))
        self.btn_upgrade.setEnabled(has_library and entry is not None and entry.kind == "flow"
                                    and entry.default_version is not None)
        runnable = self._runnable(entry)
        self.btn_run.setEnabled(has_library and runnable)
        self.btn_run.setToolTip("" if runnable else "只有已发布且启用的条目才能打开运行面板")

    def _runnable(self, entry):
        """Published, enabled and with a usable default revision; algorithms are view-only."""
        if entry is None or self.library is None:
            return False
        try:
            return any(item["plugin_id"] == entry.plugin_id for item in self.library.actions())
        except LibraryError:
            return False

    # ------------------------------------------------------------------ 操作

    def _ask(self, text) -> bool:
        if callable(self.confirm):
            return bool(self.confirm(text))
        box = QMessageBox(self)
        box.setWindowTitle("个人插件")
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        return box.exec_() == QMessageBox.Yes

    def _report(self, text, *, error=False):
        self.message = text
        self.status.setStyleSheet(
            f"color: {theme.DANGER if error else theme.TEXT_2}; font-size: 12px;")
        self.status.setText(text)

    def on_toggle(self):
        entry = self.selected_entry()
        if self.library is None or entry is None:
            return
        try:
            self.library.set_enabled(entry.plugin_id, not entry.enabled)
        except LibraryError as exc:
            self._report("操作未完成：" + library_reason(exc), error=True)
            return
        turned_on = not entry.enabled
        self.refresh(select=entry.plugin_id)
        self._report(f"已{'启用' if turned_on else '停用'} {entry.plugin_id}。"
                     "内置助手与外部 MCP 都按这里的状态判断。")

    def on_default(self):
        entry, revision = self.selected_entry(), self.selected_revision()
        if self.library is None or entry is None or revision is None:
            return
        try:
            self.library.set_default(entry.plugin_id, revision.version)
        except LibraryError as exc:
            self._report("默认版本未改变：" + library_reason(exc), error=True)
            return
        self.refresh(select=entry.plugin_id)
        self._report(f"{entry.plugin_id} 的默认版本已指向 v{revision.version}；绑定旧版本的流程不受影响。")

    def on_delete(self):
        entry, revision = self.selected_entry(), self.selected_revision()
        if self.library is None or entry is None or revision is None:
            return
        if not self._ask(f"删除 {entry.plugin_id} v{revision.version}？\n"
                         "仍被流程引用、是默认版本或最后一个可用版本时会被拒绝。"):
            return
        try:
            self.library.remove_revision(entry.plugin_id, revision.version)
        except LibraryError as exc:
            self._report(f"不能删除 v{revision.version}：" + library_reason(exc), error=True)
            self.refresh(select=entry.plugin_id)
            return
        self.refresh(select=entry.plugin_id)
        self._report(f"已删除 {entry.plugin_id} v{revision.version}。")

    def on_diff(self):
        entry = self.selected_entry()
        before, after = self.diff_from.currentData(), self.diff_to.currentData()
        if self.library is None or entry is None or before is None or after is None:
            return
        if before == after:
            self._report("请选择两个不同的修订再显示差异。", error=True)
            return
        try:
            diff = self.library.diff(entry.plugin_id, before, after)
        except LibraryError as exc:
            self._report("无法读取差异：" + library_reason(exc), error=True)
            self.refresh(select=entry.plugin_id)
            return
        self.last_diff = diff_text(diff)
        self.diff_view.setPlainText(self.last_diff)
        self._report(f"{entry.plugin_id}：v{before} → v{after}，"
                     f"共 {len(diff.get('changes') or ())} 处变化。")

    # ------------------------------------------------------------------ 升级绑定

    def upgrade_candidates(self):
        """选中流程默认修订绑定的算法：当前版本、库里可用的默认版本和名称。"""
        entry = self.selected_entry()
        if self.library is None or entry is None or entry.kind != "flow" or entry.default_version is None:
            return []
        try:
            dependencies = self.library.dependencies(entry.plugin_id, entry.default_version)
        except LibraryError:
            return []
        found, seen = [], set()
        for plugin_id, version, _digest in dependencies:
            if plugin_id in seen:
                continue
            seen.add(plugin_id)
            target_entry = self.library.entry(plugin_id)
            try:
                target = self.library.default(plugin_id)
            except LibraryError:
                target = None
            usable = bool(
                target is not None and target.state == USABLE and target.enabled
                and target_entry is not None and target_entry.enabled)
            found.append({"plugin_id": plugin_id, "version": version,
                          "target": target.version if target is not None else None,
                          "usable": usable,
                          "name": target_entry.name if target_entry is not None else plugin_id})
        return found

    def upgrade_binding(self, plugin_id, *, confirm=None):
        """把流程里一个算法绑定换到库里当前的默认版本，展示差异并重新校验后发布。"""
        entry = self.selected_entry()
        if self.library is None or entry is None or entry.kind != "flow" or entry.default_version is None:
            self._report("先选中一条已发布的流程条目。", error=True)
            return {"ok": False, "reason": "no_flow"}
        flow_id, current = entry.plugin_id, entry.default_version
        try:
            upgraded = bind_default(self.library.payload(flow_id, current), plugin_id, self.library)
        except LibraryError as exc:
            self._report("无法升级：" + library_reason(exc), error=True)
            return {"ok": False, "reason": str(exc.code)}
        except FlowError as exc:
            self._report("无法升级：" + flow_error_text(exc), error=True)
            return {"ok": False, "reason": str(exc.code)}
        try:
            revision = self.library.save_draft(flow_id, "flow", upgraded)
        except LibraryError as exc:
            self._report("无法保存升级草稿：" + library_reason(exc), error=True)
            return {"ok": False, "reason": str(exc.code)}
        try:
            diff = self.library.diff(flow_id, current, revision.version)
        except LibraryError as exc:
            self._report("无法读取差异：" + library_reason(exc), error=True)
            return {"ok": False, "reason": str(exc.code), "draft": revision.version}
        self.last_diff = diff_text(diff)
        self.diff_view.setPlainText(self.last_diff)
        if revision.version == current or not diff.get("changes"):
            self.refresh(select=flow_id)
            self._report(f"{flow_id} v{current} 已经绑定 {plugin_id} 的默认版本，无需升级。")
            return {"ok": True, "reason": "unchanged", "version": current}
        target = self.library.default(plugin_id)
        text = (f"把流程 {flow_id} 的算法绑定升级到 {plugin_id} "
                f"v{target.version if target is not None else '?'}？\n\n" + self.last_diff
                + "\n\n确认后会重新做静态检查，通过才发布为新的默认版本；旧修订保持不变。")
        ask = confirm if confirm is not None else self.confirm
        approved = bool(ask(text)) if callable(ask) else self._ask(text)
        if not approved:
            note = ""
            try:
                self.library.remove_revision(flow_id, revision.version)
                removed = True
            except LibraryError as exc:
                removed = False
                note = library_reason(exc)
            self.refresh(select=flow_id)
            if removed:
                self._report(f"已取消升级，删除了刚建的草稿 v{revision.version}；"
                             f"{flow_id} 仍是 v{current}。")
                return {"ok": False, "reason": "cancelled", "version": current, "removed": True}
            self._report(f"已取消升级；{flow_id} 仍是 v{current}。"
                         f"新草稿 v{revision.version} 保留（{note}）。")
            return {"ok": False, "reason": "cancelled", "version": current,
                    "removed": False, "draft": revision.version}
        problems = check_flow(upgraded, resolve=lambda reference: resolve_action(self.library, reference))
        if problems:
            self.refresh(select=flow_id)
            self._report("升级后的声明还有静态问题，未发布：\n"
                         + "\n".join(flow_problem_text(problem) for problem in problems[:6])
                         + f"\n草稿 v{revision.version} 保留，可删除或继续修改。", error=True)
            return {"ok": False, "reason": "invalid", "draft": revision.version, "problems": problems}
        try:
            published = self.library.mark_usable(flow_id, revision.version,
                                                 {"checked": "static", "problems": 0})
        except LibraryError as exc:
            self._report("发布失败：" + library_reason(exc), error=True)
            return {"ok": False, "reason": str(exc.code), "draft": revision.version}
        self.refresh(select=flow_id)
        self._report(f"已升级并发布 {flow_id} v{published.version}；原修订 v{current} 保持不变，"
                     "可用「设为默认版本」回退。")
        return {"ok": True, "reason": "published", "version": published.version, "from": current}

    def on_upgrade(self):
        """按钮入口：选中流程、选定绑定的算法，再走一次升级。"""
        entry = self.selected_entry()
        if self.library is None or entry is None:
            return None
        if entry.kind != "flow":
            self._report("只有流程条目有算法绑定可以升级。", error=True)
            return None
        if entry.default_version is None:
            self._report("这条流程还没有可用的默认版本。", error=True)
            return None
        candidates = self.upgrade_candidates()
        if not candidates:
            self._report("这条流程没有绑定算法，无需升级。")
            return None
        if len(candidates) > 1:
            from PyQt5.QtWidgets import QInputDialog
            titles = [f"{item['name']}（{item['plugin_id']} v{item['version']} → "
                      f"v{item['target'] if item['target'] is not None else '?'}）"
                      for item in candidates]
            title, accepted = QInputDialog.getItem(self, "升级绑定", "选择要升级的算法", titles, 0, False)
            if not accepted:
                return None
            chosen = candidates[titles.index(title)]
        else:
            chosen = candidates[0]
        if not chosen["usable"]:
            self._report(f"{chosen['name']} 没有可用且启用的默认版本，无法升级。", error=True)
            return None
        return self.upgrade_binding(chosen["plugin_id"])

    # ------------------------------------------------------------------ 运行

    def on_run(self):
        """「运行…」打开宿主生成的面板；算法条目只显示标准参数面板，执行未开放。"""
        entry = self.selected_entry()
        if self.library is None or entry is None:
            return None
        if self.host is None:
            self._report("没有可用的主窗口，无法打开运行面板。", error=True)
            return None
        if not self._runnable(entry):
            self._report("这条流程还没有可调用的默认版本（草案、停用或依赖不可用）。" if entry.kind == "flow"
                         else "这个算法还没有可用的默认版本（草案或已停用）。", error=True)
            return None
        dialog = FlowRunDialog(self.host, self.library, self,
                               action_id=f"library:{entry.plugin_id}")
        self._run_dialog = dialog
        dialog.show()
        return dialog

    def shutdown(self):
        """关闭面板时关掉运行窗口并撤销它自己的授权，可重复调用。"""
        dialog, self._run_dialog = self._run_dialog, None
        if dialog is not None:
            try:
                dialog.close()
            except RuntimeError:
                pass
