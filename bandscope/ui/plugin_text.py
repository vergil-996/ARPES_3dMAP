"""Public, plugin-scoped text bindings for dynamic Qt content.

Create one PluginText per activated plugin. A binding stores its source and
format arguments, never text read back from the translated widget.
"""
from __future__ import annotations

from typing import Any
from weakref import WeakKeyDictionary, WeakMethod

from bandscope.contracts.services import EVENT_SHELL_LANGUAGE_CHANGED, KERNEL_I18N_SERVICE


class PluginText:
    """Use the host language service when available, otherwise show source text."""

    def __init__(self, ctx: Any = None):
        self.scope = getattr(ctx, "plugin_id", "")
        get_service = getattr(ctx, "get_service", None)
        self._service = get_service(KERNEL_I18N_SERVICE, required=False) if get_service else None
        self._bindings = WeakKeyDictionary()
        self._callbacks = set()
        self._subscription = None
        if self._service is not None and hasattr(ctx, "subscribe"):
            self._subscription = ctx.subscribe(EVENT_SHELL_LANGUAGE_CHANGED, self._refresh)

    def tr(self, source: str, **values: Any) -> str:
        """Translate one source template. Pass user data as named arguments."""
        if self._service is not None:
            return self._service.tr(source, scope=self.scope, **values)
        return source.format(**values) if values else source

    def bind(self, widget, source: str, *, tooltip: str | None = None, **values: Any) -> None:
        """Bind a label, button or action. Rebinding replaces the previous values."""
        widget.setProperty("i18nSkip", True)
        self._bindings[widget] = (source, tooltip, values)
        self._render(widget, source, tooltip, values)

    def _render(self, widget, source, tooltip, values):
        widget.setText(self.tr(source, **values))
        if tooltip is not None:
            widget.setToolTip(self.tr(tooltip, **values))

    def watch(self, callback) -> None:
        """Run a bound method now and again on language changes, without retaining its owner."""
        self._callbacks.add(WeakMethod(callback))
        callback()

    def _refresh(self, _event=None):
        from PyQt5 import sip
        from PyQt5.QtCore import QObject

        for widget, values in list(self._bindings.items()):
            if sip.isdeleted(widget):
                self._bindings.pop(widget, None)
            else:
                self._render(widget, *values)
        for ref in tuple(self._callbacks):
            callback = ref()
            if callback is None or (isinstance(callback.__self__, QObject)
                                    and sip.isdeleted(callback.__self__)):
                self._callbacks.discard(ref)
            else:
                callback()

    def close(self) -> None:
        """Drop all bindings and the subscription when the plugin is deactivated."""
        self._bindings.clear()
        self._callbacks.clear()
        self._service = None
        subscription, self._subscription = self._subscription, None
        if subscription is not None:
            subscription.release()
