"""Translate presentation properties in place. Never replace pages or edit models."""
from __future__ import annotations

import logging
import re

from PyQt5 import QtCore as C, QtWidgets as W, sip

from bandscope.core import i18n

_log = logging.getLogger(__name__)
_PARAM = re.compile(r"\{(v\d+)\}")
_NAME_FIELDS = {"source_summary_file", "source_summary_name", "source_summary_meta", "single_source_badge"}


class DisplayStrings:
    """Index legacy Chinese UI sources once per set of active plugins.

    Only built-in sources participate in the shared index. External catalogues
    always require the owner's scope, so a plugin cannot replace shell messages.
    """

    def __init__(self):
        self.version = -1
        self.exact = {}
        self.patterns = {}
        self.suffixes = {}

    def _rebuild(self):
        self.version = i18n.revision()
        self.exact.clear()
        self.patterns.clear()
        self.suffixes.clear()
        for scope, catalog in i18n.catalogs():
            if scope and not scope.startswith("builtin."):
                continue
            for source, key in catalog.keys.items():
                if not source:
                    continue
                entry = (catalog, key)
                self.exact.setdefault(source, entry)
                parts = _PARAM.split(source)
                # Only compile escaped literals, anchored by a display prefix
                # or suffix. Untrusted plugin templates use explicit bindings.
                if not (3 <= len(parts) <= 9 and max(len(parts[0]), len(parts[-1])) >= 2):
                    continue
                if any(not x for x in parts[2:-1:2]):
                    continue
                regex = re.escape(parts[0]) + "".join(
                    "(?P<" + name + ">.*?)" + re.escape(literal)
                    for name, literal in zip(parts[1::2], parts[2::2])
                )
                if len(set(parts[1::2])) == len(parts[1::2]):
                    index, anchor = ((self.patterns, source[:2]) if len(parts[0]) >= 2
                                     else (self.suffixes, source[-2:]))
                    index.setdefault(anchor, []).append((re.compile(regex, re.DOTALL), catalog, key))
        for index in (self.patterns, self.suffixes):
            for values in index.values():
                values.sort(key=lambda item: len(item[2]), reverse=True)

    def render(self, source, scope=""):
        if not source:
            return source
        if self.version != i18n.revision():
            self._rebuild()
        code = i18n.current_language()
        if scope:
            value = i18n.tr(source, scope=scope)
            if value != source or not scope.startswith("builtin."):
                return value
        if source in self.exact:
            catalog, key = self.exact[source]
            return catalog.lookup(key, code) or source
        if code != "zh" and len(source) < 2048:
            for pattern, catalog, key in (*self.patterns.get(source[:2], ()),
                                          *self.suffixes.get(source[-2:], ())):
                matched = pattern.fullmatch(source)
                if matched:
                    target = catalog.lookup(key, code) or source
                    values = matched.groupdict()
                    # Only resolve known enum values here. Other parameters
                    # (file paths, user labels, numbers) are always opaque.
                    for name, value in values.items():
                        if value in ("深色", "浅色", "平滑", "直线") and (
                                "主题" in key or "插值" in key):
                            values[name] = i18n.tr(value)
                    return _PARAM.sub(lambda m: values.get(m[1], m[0]), target)
        return source


_strings = DisplayStrings()


def display_text(text, scope=""):
    return _strings.render(text, scope)


def _update(obj, token, current, setter, scope):
    if not isinstance(current, str) or not current:
        return
    # Dynamic properties survive destruction of temporary Python wrappers.
    name = "_bs_i18n_" + token
    old = obj.property(name)
    source = old[0] if old and old[1] == current else current
    rendered = display_text(source, scope)
    if rendered != current:
        obj.setProperty(name, [source, rendered])
        setter(rendered)
    elif old and old[1] != current:
        obj.setProperty(name, None)


def _refresh(obj):
    if obj.property("i18nSkip") or obj.objectName() in _NAME_FIELDS:
        return
    scope = obj.property("i18nScope") or ""
    if not scope:
        ancestor = obj.parent()
        while ancestor is not None:
            scope = ancestor.property("i18nScope") or ""
            if scope:
                break
            ancestor = ancestor.parent()
    if isinstance(obj, (W.QAbstractButton, W.QLabel, W.QAction)):
        _update(obj, "label", obj.text(), obj.setText, scope)
    if isinstance(obj, W.QGroupBox):
        _update(obj, "group", obj.title(), obj.setTitle, scope)
    if isinstance(obj, (W.QLineEdit, W.QPlainTextEdit, W.QTextEdit)):
        _update(obj, "hint", obj.placeholderText(), obj.setPlaceholderText, scope)
    if isinstance(obj, W.QWidget):
        if obj.isWindow():
            _update(obj, "window", obj.windowTitle(), obj.setWindowTitle, scope)
        _update(obj, "accessible", obj.accessibleName(), obj.setAccessibleName, scope)
        _update(obj, "description", obj.accessibleDescription(), obj.setAccessibleDescription, scope)
    _update(obj, "tip", obj.toolTip(), obj.setToolTip, scope)
    _update(obj, "status", obj.statusTip(), obj.setStatusTip, scope)
    _update(obj, "help", obj.whatsThis(), obj.setWhatsThis, scope)
    if isinstance(obj, W.QMenu):
        for action in obj.actions():
            _refresh(action)
    if isinstance(obj, W.QComboBox) and not obj.isEditable():
        # Keep values, model indices and current selection intact. Never write
        # text back into an editable field or a shared application model.
        if obj.model().parent() is not obj:
            return
        with C.QSignalBlocker(obj):
            for i in range(obj.count()):
                _update(obj, "item%d" % i, obj.itemText(i),
                        lambda text: obj.setItemText(i, text), scope)
    if isinstance(obj, W.QTabWidget):
        for i in range(obj.count()):
            _update(obj, "tab%d" % i, obj.tabText(i),
                    lambda text: obj.setTabText(i, text), scope)
    if isinstance(obj, W.QTableWidget):
        for i in range(obj.columnCount()):
            item = obj.horizontalHeaderItem(i)
            if item:
                _update(obj, "column%d" % i, item.text(), item.setText, scope)


class LanguageFilter(C.QObject):
    """Handle controls created after a switch, including late progress and errors."""

    def __init__(self, app):
        super().__init__(app)
        self.busy = False
        self.translator = None
        self.qt_language = None
        self.listening = False
        self.sync_filter()

    def sync_filter(self):
        # Source-language windows need no Python callback for every Qt event.
        required = i18n.current_language() != "zh"
        if required != self.listening:
            if required:
                self.parent().installEventFilter(self)
            else:
                self.parent().removeEventFilter(self)
            self.listening = required

    def apply(self, obj):
        if self.busy or sip.isdeleted(obj):
            return
        self.busy = True
        try:
            _refresh(obj)
        except RuntimeError:
            # A native window may already be closing.
            if not sip.isdeleted(obj):
                _log.debug("Window closing during language refresh", exc_info=True)
        except Exception:
            _log.exception("Cannot refresh %s", type(obj).__name__)
        finally:
            self.busy = False

    def eventFilter(self, obj, event):
        if self.busy or i18n.current_language() == "zh":
            return False
        kind = event.type()
        if kind in (C.QEvent.Show, C.QEvent.WindowTitleChange, C.QEvent.ToolTipChange):
            if isinstance(obj, W.QWidget):
                self.apply(obj)
        elif kind == C.QEvent.ActionAdded and isinstance(obj, W.QMenu):
            self.apply(event.action())
        elif kind == C.QEvent.LayoutRequest and isinstance(obj, W.QWidget):
            for child in obj.children():
                if isinstance(child, (W.QLabel, W.QAbstractButton, W.QGroupBox)):
                    self.apply(child)
        return False

    def install_qt_language(self):
        code = i18n.current_language()
        if self.qt_language == code:
            return
        self.qt_language = code
        app = self.parent()
        if self.translator is not None:
            app.removeTranslator(self.translator)
            self.translator = None
        if code in ("zh", "de"):
            translator = C.QTranslator()
            path = C.QLibraryInfo.location(C.QLibraryInfo.TranslationsPath)
            suffix = "zh_CN" if code == "zh" else "de"
            if translator.load("qtbase_" + suffix, path) or translator.load("qt_" + suffix, path):
                self.translator = translator
                app.installTranslator(translator)


def install():
    app = W.QApplication.instance()
    if not isinstance(app, W.QApplication):
        return None
    if not hasattr(app, "_bs_language_filter"):
        app._bs_language_filter = LanguageFilter(app)
    else:
        app._bs_language_filter.sync_filter()
    return app._bs_language_filter


def refresh_windows():
    handler = install()
    if handler is None:
        return
    handler.install_qt_language()
    for widget in W.QApplication.allWidgets():
        handler.apply(widget)
        if not sip.isdeleted(widget):
            callback = getattr(widget, "retranslate_ui", None)
            if callable(callback):
                try:
                    callback()
                except Exception:
                    _log.exception("Language update failed for %s", type(widget).__name__)
