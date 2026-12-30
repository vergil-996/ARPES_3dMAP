"""Observe only this test's Windows Qt objects while keeping them off the desktop."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from unittest.mock import patch

from PyQt5.QtCore import QCoreApplication, QEvent, QObject, Qt, QTimer
from PyQt5.QtWidgets import QApplication, QWidget
from PyQt5 import sip

from .soak_host import dump


class WindowProbe(QObject):
    def __init__(self, app):
        super().__init__()
        self.app=app
        self.user32=ctypes.WinDLL("user32")
        for name in ("IsWindow","IsWindowVisible"):
            call=getattr(self.user32,name)
            call.argtypes=[wintypes.HWND]
            call.restype=wintypes.BOOL
        self.user32.GetForegroundWindow.argtypes=[]
        self.user32.GetForegroundWindow.restype=wintypes.HWND
        self.results=dict(observations=0,native_handles=0,visible=0,foreground=0)

    @staticmethod
    def protect(widget):
        if widget.isWindow():
            widget.setAttribute(Qt.WA_ShowWithoutActivating)
            widget.setAttribute(Qt.WA_DontShowOnScreen)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Polish,QEvent.Show,QEvent.WindowActivate):
            if isinstance(watched,QWidget) and watched.isWindow():
                self.protect(watched)
                if event.type()==QEvent.WindowActivate:
                    self.check(watched)
        return False

    def check(self, widget):
        # Do not force a handle into existence while polling unrelated
        # transient Qt children. No foreground handle is retained.
        if not widget.testAttribute(Qt.WA_WState_Created) or not widget.windowHandle():
            return
        hwnd=int(widget.winId())
        self.results["observations"]+=1
        self.results["native_handles"]+=int(bool(self.user32.IsWindow(hwnd)))
        if self.user32.IsWindowVisible(hwnd):
            self.results["visible"]+=1
            widget.hide()
        if self.user32.GetForegroundWindow()==hwnd:
            self.results["foreground"]+=1

    def poll(self):
        for widget in QApplication.topLevelWidgets():
            self.check(widget)

    def assert_hidden(self):
        self.poll()
        if self.results["visible"] or self.results["foreground"]:
            raise RuntimeError("A disposable Qt window was unexpectedly exposed")


@contextmanager
def hidden_windows(app, out):
    if app.platformName()!="windows":
        raise RuntimeError("A real Windows QPA process is required for this check")
    probe=WindowProbe(app)
    show=QWidget.show
    def show_quiet(widget):
        probe.protect(widget)
        return show(widget)
    with ExitStack() as stack:
        app.installEventFilter(probe)
        stack.callback(app.removeEventFilter,probe)
        stack.enter_context(patch.object(QWidget,"show",show_quiet))
        stack.enter_context(patch.object(QWidget,"activateWindow",lambda widget:None))
        stack.enter_context(patch.object(QWidget,"raise_",lambda widget:None))
        timer=QTimer()
        timer.setInterval(100)
        timer.timeout.connect(probe.poll)
        timer.start()
        stack.callback(timer.stop)
        app.soak_probe=probe
        try:
            # A real test-only window must first prove that the Qt attribute
            # suppresses display but still creates a valid native handle.
            window=QWidget()
            probe.protect(window)
            window.show()
            hwnd=int(window.winId())
            app.processEvents()
            probe.assert_hidden()
            if not probe.user32.IsWindow(hwnd):
                raise RuntimeError("Native window creation failed")
            window.close()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
            if not sip.isdeleted(window) or probe.user32.IsWindow(hwnd):
                raise RuntimeError("Native window was not destroyed")
            probe.results["preflight"]=True
            dump(out/"windows.json",probe.results)
            yield probe
            probe.assert_hidden()
        finally:
            dump(out/"windows.json",probe.results)
            del app.soak_probe


def close_and_reopen_panel(h):
    probe=h.app.soak_probe
    panel=h.panel
    probe.assert_hidden()
    hwnd=int(panel.winId())
    state=dict(was_visible=panel.isVisible(),native=bool(probe.user32.IsWindow(hwnd)),
               mapped=bool(probe.user32.IsWindowVisible(hwnd)),
               foreground=probe.user32.GetForegroundWindow()==hwnd,
               platform=h.app.platformName(),before_jobs=h.rt.jobs.stats()["running_heavy"])
    # Closing during analysis normally collapses the panel to its buoy.
    # Additionally dispose that panel through the runtime and verify the
    # actual HWND disappears while the same runtime and jobs stay alive.
    panel.close()
    state["visible"]=panel.isVisible()
    h.rt.close_panel()
    if not sip.isdeleted(panel):
        panel.deleteLater()
    QCoreApplication.sendPostedEvents(None,QEvent.DeferredDelete)
    state.update(destroyed=bool(sip.isdeleted(panel) and not probe.user32.IsWindow(hwnd)),
                 after_jobs=h.rt.jobs.stats()["running_heavy"])
    h.panel=h.rt.open_panel(animate=False)
    h.app.processEvents()
    probe.assert_hidden()
    state["reopened"]=bool(h.panel.isVisible() and probe.user32.IsWindow(int(h.panel.winId())))
    return state
