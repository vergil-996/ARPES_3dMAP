# -*- coding: utf-8 -*-
"""扩展点驱动的设置窗口（迁入 builtin.shell）。

设置页不再硬编码在主窗口或设置窗口里：

- 左侧分类来自 `settings.categories` 槽位的标准锚点
  （`anchor:settings.general` / `plugins` / `providers` / `agent` / `updates`）；
- 每个具体设置页由插件经 `ext.settings_pages` 贡献 `SettingsPageSpec`
  （`category` 取上述锚点 ID，`factory(parent, ctx)` 返回 QWidget）；
- 外壳自身也通过同一扩展点贡献「插件管理」与「核心服务提供者」两页；
- 页面懒语义：构造/显示时读取注册表；贡献变化后下次显示自动重建；隐藏或关闭时
  调用页面 `shutdown()` 钩子，卸载/停用时销毁页面控件。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QStackedWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from bandscope.contracts.services import EXT_SETTINGS_PAGES
from bandscope.contracts.ui import SettingsPageSpec
from bandscope.kernel.caller import caller_scope
from bandscope.ui.i18n import display_text

#: 标准设置分类锚点及其中文展示名（顺序即导航顺序）。
CATEGORY_TITLES: Tuple[Tuple[str, str], ...] = (
    ("anchor:settings.general", "通用"),
    ("anchor:settings.plugins", "应用管理"),
    ("anchor:settings.providers", "核心服务"),
    ("anchor:settings.agent", "Agent"),
    ("anchor:settings.updates", "更新"),
)

_CATEGORY_TITLE_MAP: Dict[str, str] = dict(CATEGORY_TITLES)


def _category_title(anchor_id: str) -> str:
    if anchor_id in _CATEGORY_TITLE_MAP:
        return _CATEGORY_TITLE_MAP[anchor_id]
    text = str(anchor_id or "")
    if text.startswith("anchor:settings."):
        return text[len("anchor:settings."):]
    if text.startswith("anchor:"):
        return text[len("anchor:"):]
    return text or "其他"


class SettingsDialog(QDialog):
    """外壳设置窗口。生命周期由 `ShellService` 持有。"""

    def __init__(
        self,
        shell_service: Any,
        parent: Optional[QWidget] = None,
        *,
        context_resolver: Optional[Callable[[SettingsPageSpec], Any]] = None,
    ) -> None:
        super().__init__(parent)
        self._shell = shell_service
        self._context_resolver = context_resolver
        self.setObjectName("ShellSettingsDialog")
        self.setWindowTitle("设置")
        self.resize(1040, 680)

        self._specs: Dict[str, SettingsPageSpec] = {}
        self._spec_signature: Tuple[Any, ...] = ()
        self._page_items: Dict[str, QTreeWidgetItem] = {}
        self._page_widgets: Dict[str, QWidget] = {}
        self._page_containers: Dict[str, QWidget] = {}
        self._category_items: Dict[str, QTreeWidgetItem] = {}
        self._current_page_id = ""
        self._cleaned = False

        self.navigation = QTreeWidget(self)
        self.navigation.setObjectName("SettingsNavigation")
        self.navigation.setHeaderHidden(True)
        self.navigation.setAccessibleName("设置分类")
        self.navigation.setIndentation(14)
        self.navigation.setMinimumWidth(174)
        self.navigation.setSelectionMode(QAbstractItemView.SingleSelection)
        self.stack = QStackedWidget(self)
        self.stack.setObjectName("SettingsStack")

        # 左侧导航列：分类树 + settings.categories 槽位宿主（真实消费契约槽位）。
        self.category_slot_host = self._make_category_slot_host(self)
        left_column = QWidget(self)
        left_column.setObjectName("SettingsNavigationColumn")
        left_layout = QVBoxLayout(left_column)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)
        left_layout.addWidget(self.navigation, 1)
        if self.category_slot_host is not None:
            left_layout.addWidget(self.category_slot_host, 0)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)
        layout.addWidget(left_column)
        layout.addWidget(self.stack, 1)

        self.refresh_pages()
        self.navigation.currentItemChanged.connect(self._on_current_item_changed)
        self.apply_theme()

    def apply_theme(self) -> None:
        from bandscope.ui import theme

        self.setStyleSheet(f"QDialog#ShellSettingsDialog {{ background-color: {theme.BG_0}; }}")

    # -- 页面发现与重建 ---------------------------------------------------

    def _make_category_slot_host(self, parent: QWidget) -> Optional[QWidget]:
        maker = getattr(self._shell, "make_category_host", None)
        if not callable(maker):
            return None
        try:
            host = maker(parent)
        except Exception:
            return None
        if not isinstance(host, QWidget):
            return None
        host.setObjectName("SettingsCategorySlotHost")
        return host

    def _refresh_category_slot(self) -> None:
        host = self.category_slot_host
        if host is None:
            return
        refresh = getattr(host, "refresh", None)
        if callable(refresh):
            try:
                refresh()
            except RuntimeError:
                pass

    def _collect_specs(self) -> List[SettingsPageSpec]:
        specs: List[SettingsPageSpec] = []
        getter = getattr(self._shell, "settings_page_specs", None)
        if not callable(getter):
            return specs
        try:
            raw = list(getter() or ())
        except Exception:
            raw = []
        seen = set()
        for spec in raw:
            if not isinstance(spec, SettingsPageSpec):
                continue
            if spec.page_id in seen:
                continue
            seen.add(spec.page_id)
            specs.append(spec)
        return specs

    @staticmethod
    def _sorted_specs(specs: Sequence[SettingsPageSpec]) -> List[SettingsPageSpec]:
        category_order = {anchor: index for index, (anchor, _title) in enumerate(CATEGORY_TITLES)}
        return sorted(
            specs,
            key=lambda spec: (
                category_order.get(spec.category, len(category_order)),
                str(spec.category),
                float(spec.order),
                str(spec.page_id),
            ),
        )

    def _dispose_pages(self) -> None:
        for page_id, widget in list(self._page_widgets.items()):
            try:
                shutdown = getattr(widget, "shutdown", None)
                if callable(shutdown):
                    shutdown()
            except Exception:
                pass
            try:
                widget.setParent(None)
                widget.deleteLater()
            except RuntimeError:
                pass
        self._page_widgets.clear()
        self._page_containers.clear()
        self._page_items.clear()
        self._category_items.clear()
        while self.stack.count():
            widget = self.stack.widget(0)
            self.stack.removeWidget(widget)
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _resolve_page_context(self, spec: SettingsPageSpec) -> Any:
        """解析设置页贡献方自己的 PluginContext；拿不到时失败关闭（返回 None）。"""
        resolver = self._context_resolver
        if resolver is None:
            direct = getattr(self._shell, "resolve_settings_context", None)
            if callable(direct):
                resolver = direct
            else:
                raw = getattr(self._shell, "_resolve_contribution_context", None)
                if callable(raw):
                    resolver = lambda page_spec: raw(EXT_SETTINGS_PAGES, page_spec)  # noqa: E731
        if not callable(resolver):
            return None
        with caller_scope("builtin.shell"):
            try:
                return resolver(spec)
            except Exception:
                return None

    def _make_page_widget(self, spec: SettingsPageSpec) -> QWidget:
        logger = getattr(self._shell, "logger", None)
        ctx = self._resolve_page_context(spec)
        if ctx is None:
            if logger is not None:
                try:
                    logger.warning(
                        "设置页 %s 的贡献方上下文不可用，已跳过工厂调用。", spec.page_id
                    )
                except Exception:
                    pass
            label = QLabel(
                f"设置页加载失败：{spec.title}（{spec.page_id}）\n无法获取贡献方上下文。",
                self.stack,
            )
            label.setWordWrap(True)
            label.setProperty("settingsPageError", True)
            return label
        try:
            with caller_scope(getattr(ctx, "plugin_id", None), context=ctx):
                widget = spec.factory(self.stack, ctx)
            if widget is None:
                raise ValueError("设置页工厂返回了空控件。")
            if not isinstance(widget, QWidget):
                raise TypeError(
                    f"设置页工厂必须返回 QWidget，实际为 {type(widget).__name__}"
                )
        except Exception as exc:  # noqa: BLE001 - 单个设置页失败不能拖垮设置窗口
            if logger is not None:
                try:
                    logger.warning("设置页 %s 创建失败：%s", spec.page_id, exc)
                except Exception:
                    pass
            widget = QLabel(f"设置页加载失败：{spec.title}（{spec.page_id}）\n{exc}", self.stack)
            widget.setWordWrap(True)
            widget.setProperty("settingsPageError", True)
        if not widget.property("i18nScope"):
            widget.setProperty("i18nScope", getattr(ctx, "plugin_id", ""))
        if bool(widget.property("noOuterScroll")):
            return widget
        scroll = QScrollArea(self.stack)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        scroll.setStyleSheet(
            "QScrollArea { background: transparent; border: none; }"
            "QScrollArea > QWidget > QWidget { background: transparent; }"
        )
        scroll.setWidget(widget)
        return scroll

    def refresh_pages(self) -> bool:
        """重新读取 `ext.settings_pages`；贡献集合变化时重建导航与页面。"""
        self._refresh_category_slot()
        specs = self._sorted_specs(self._collect_specs())
        signature = tuple(
            (spec.page_id, spec.title, spec.category, float(spec.order), id(spec.factory))
            for spec in specs
        )
        if signature == self._spec_signature and self._page_widgets:
            return False
        previous = self._current_page_id
        self._dispose_pages()
        self._specs = {spec.page_id: spec for spec in specs}
        self._spec_signature = signature
        self.navigation.blockSignals(True)
        self.navigation.clear()

        if not specs:
            placeholder = QLabel("没有可用的设置页。", self.stack)
            placeholder.setAlignment(Qt.AlignCenter)
            self.stack.addWidget(placeholder)
            self._current_page_id = ""
            self.navigation.blockSignals(False)
            return True

        category_anchors: List[str] = [anchor for anchor, _title in CATEGORY_TITLES]
        for spec in specs:
            if spec.category not in category_anchors:
                category_anchors.append(spec.category)
        by_category: Dict[str, List[SettingsPageSpec]] = {}
        for spec in specs:
            by_category.setdefault(spec.category, []).append(spec)

        first_page_id = ""
        for anchor in category_anchors:
            entries = by_category.get(anchor)
            if not entries:
                continue
            entries.sort(key=lambda spec: (float(spec.order), str(spec.page_id)))
            category_item = QTreeWidgetItem(self.navigation, [_category_title(anchor)])
            category_item.setFlags(category_item.flags() & ~Qt.ItemIsSelectable)
            font = category_item.font(0)
            font.setBold(True)
            category_item.setFont(0, font)
            self._category_items[anchor] = category_item
            for spec in entries:
                page_item = QTreeWidgetItem(category_item, [spec.title])
                page_item.setData(0, Qt.UserRole, spec.page_id)
                page_item.setToolTip(0, spec.page_id)
                container = self._make_page_widget(spec)
                container.setObjectName(f"settingsPageContainer::{spec.page_id}")
                self.stack.addWidget(container)
                self._page_items[spec.page_id] = page_item
                self._page_widgets[spec.page_id] = self._unwrap_page_widget(container)
                self._page_containers[spec.page_id] = container
                if not first_page_id:
                    first_page_id = spec.page_id

        self.navigation.expandAll()
        self.navigation.blockSignals(False)
        target = previous if previous in self._page_items else first_page_id
        if target:
            self._select_page_item(target)
        else:
            self._current_page_id = ""
        self.retranslate_ui()
        return True

    def retranslate_ui(self):
        for anchor, item in self._category_items.items():
            item.setText(0, display_text(_category_title(anchor)))
        for page_id, item in self._page_items.items():
            source = self._specs[page_id].title
            scope = page_id.split(":", 1)[0]
            if page_id == "builtin.shell:language":
                title = display_text("语言")
                item.setText(0, title if title == "Language" else title + " / Language")
            else:
                item.setText(0, display_text(source, scope) if ":" in page_id else display_text(source))
        width = self.navigation.sizeHintForColumn(0) + 32
        self.navigation.setFixedWidth(max(174, min(340, width)))

    @staticmethod
    def _unwrap_page_widget(container: QWidget) -> QWidget:
        if isinstance(container, QScrollArea):
            inner = container.widget()
            if inner is not None:
                return inner
        return container

    # -- 查询与选择 -------------------------------------------------------

    @property
    def current_page_id(self) -> str:
        return self._current_page_id

    def available_page_ids(self) -> Tuple[str, ...]:
        return tuple(self._page_items.keys())

    def page_widget(self, page_id: str) -> Optional[QWidget]:
        return self._page_widgets.get(page_id)

    def resolve_page_id(self, key: str) -> Optional[str]:
        if not self._specs:
            return None
        text = str(key or "").strip()
        if not text:
            return next(iter(self._page_items), None)
        if text in self._specs:
            return text
        anchor = text if text.startswith("anchor:") else f"anchor:settings.{text}"
        candidates = [
            spec
            for spec in self._specs.values()
            if spec.category == anchor
        ]
        if candidates:
            candidates.sort(key=lambda spec: (float(spec.order), str(spec.page_id)))
            return candidates[0].page_id
        for spec in self._specs.values():
            if spec.page_id.endswith(":" + text) or spec.title == text:
                return spec.page_id
        return None

    def select_page(self, key: str) -> bool:
        page_id = self.resolve_page_id(key)
        if page_id is None:
            return False
        self._select_page_item(page_id)
        return True

    def select_category(self, anchor_id: str) -> bool:
        return self.select_page(anchor_id)

    def _select_page_item(self, page_id: str) -> None:
        item = self._page_items.get(page_id)
        if item is None:
            return
        self.navigation.blockSignals(True)
        self.navigation.setCurrentItem(item)
        self.navigation.blockSignals(False)
        container = self._page_containers.get(page_id)
        if container is not None:
            self.stack.setCurrentWidget(container)
        self._current_page_id = page_id

    def _on_current_item_changed(self, item, _previous) -> None:
        if item is None:
            return
        page_id = item.data(0, Qt.UserRole)
        if isinstance(page_id, str) and page_id in self._page_containers:
            self.stack.setCurrentWidget(self._page_containers[page_id])
            self._current_page_id = page_id

    # -- 生命周期 ---------------------------------------------------------

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._cleaned = False
        self.refresh_pages()
        if self._current_page_id:
            self._select_page_item(self._current_page_id)

    def _cleanup_pages(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        for widget in list(self._page_widgets.values()):
            try:
                shutdown = getattr(widget, "shutdown", None)
                if callable(shutdown):
                    shutdown()
            except Exception:
                pass

    def hideEvent(self, event) -> None:
        self._cleanup_pages()
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._cleanup_pages()
        super().closeEvent(event)

    def reject(self) -> None:
        self._cleanup_pages()
        super().reject()

    def dispose(self) -> None:
        """销毁窗口与全部页面控件（外壳卸载/停用时调用）。"""
        self._cleanup_pages()
        self._dispose_pages()
        self._specs = {}
        self._spec_signature = ()
        self._current_page_id = ""
        try:
            self.close()
        finally:
            self.deleteLater()
