"""Qt local IPC for one explicitly enabled window. No TCP listener."""
import json
import os
import secrets

from PyQt5.QtCore import QObject, QTimer
from PyQt5.QtNetwork import QLocalServer, QLocalSocket

from bandscope.builtin.agent.mcp import Protocol

MAX_LINE = 256 * 1024


class WindowBridge(QObject):
    def __init__(self, owner, pair, report):
        super().__init__(owner)
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        self.server.newConnection.connect(self.accept)
        self.protocol = None
        self.socket = None
        self.pair = pair
        self.report = report
        self.reading = False
        self._completed = {}
        self._client = None

    def open(self):
        self.stop()
        name = "bandscope-" + secrets.token_hex(24)
        if not self.server.listen(name):
            raise OSError("无法启动本地连接")
        return name

    def stop(self):
        self.server.close()
        self._completed.clear()
        self._client = None
        if self.socket:
            self.socket.abort()
            if self.socket:
                self._drop(self.socket)
        if self.protocol and self.protocol.session:
            self.protocol.session.revoke()
        self.protocol = None

    def accept(self):
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            if self.socket or self.reading:
                sock.abort()
                sock.deleteLater()
                continue
            self.socket = sock
            self.protocol = Protocol(self._authorize, self._report_tool)
            sock.setReadBufferSize(MAX_LINE + 1)
            sock.disconnected.connect(lambda s=sock: self._drop(s))
            sock.readyRead.connect(self._read)
            self._read()

    def _report_tool(self, name, args, data):
        self.report(name, args, data)
        session = self.protocol.session if self.protocol is not None else None
        hook = getattr(session, "on_reported", None)
        if callable(hook):
            try:
                hook(name, args, data, self.protocol.client if self.protocol is not None else "")
            except Exception:
                pass

    def _authorize(self, client):
        # Reconnects always require fresh local approval. Keep only the operation
        # receipts of this grant, never a live session or its permissions.
        session = self.pair(client)
        if session is not None:
            lock = getattr(session, "lock_to_analysis", None)
            if callable(lock):
                lock()
            scope = (client, session.sources, session.mode, session.directory)
            if scope == self._client:
                session.history.update(self._completed)
            else:
                self._completed.clear()
            self._client = scope
        return session

    def _drop(self, sock):
        if self.socket is sock:
            self.socket = None
            if self.protocol and self.protocol.session:
                if self.server.isListening():
                    self._completed.update(self.protocol.session.history)
                self.protocol.session.revoke()
            self.protocol = None
        sock.deleteLater()

    def _read(self):
        sock, protocol = self.socket, self.protocol
        if self.reading or not sock:
            return
        if not sock.canReadLine():
            if sock.bytesAvailable() >= MAX_LINE:
                sock.abort()
            return
        self.reading = True
        try:
            line = bytes(sock.readLine())
            reply = protocol.receive(json.loads(line))
            if sock is not self.socket:
                if protocol.session:
                    protocol.session.revoke()
                return
            if reply is not None:
                sock.write(json.dumps(reply, allow_nan=False).encode() + b"\n")
        except (ValueError, RecursionError, RuntimeError, TypeError):
            if sock is self.socket:
                sock.abort()
        finally:
            self.reading = False
        if sock is self.socket and sock.bytesAvailable():
            QTimer.singleShot(0, self._read)


def _standard_streams():
    import sys
    if sys.stdin is not None and sys.stdout is not None:
        return sys.stdin.buffer, sys.stdout.buffer
    # A Windows windowed PyInstaller bootloader leaves the Python streams unset.
    import ctypes
    import msvcrt
    get_handle = ctypes.windll.kernel32.GetStdHandle
    get_handle.restype = ctypes.c_void_p
    streams = []
    for code, mode, flag in [(-10, "rb", os.O_RDONLY), (-11, "wb", os.O_WRONLY)]:
        handle = get_handle(code)
        if not handle or handle == ctypes.c_void_p(-1).value:
            raise OSError("Missing redirected standard handle")
        streams.append(os.fdopen(msvcrt.open_osfhandle(handle, flag | os.O_BINARY), mode))
    return streams


def main(name):
    """stdio adapter. Read in a thread so that revocation also ends an idle client."""
    import re
    import threading
    from PyQt5.QtCore import QCoreApplication, pyqtSignal

    if not re.fullmatch("bandscope-[0-9a-f]{48}", name):
        return 2
    app = QCoreApplication([])
    incoming, outgoing = _standard_streams()

    class Relay(QObject):
        send = pyqtSignal(bytes)
        closed = pyqtSignal()

    relay = Relay()
    sock = QLocalSocket()
    sock.connectToServer(name)
    if not sock.waitForConnected(3000):
        return 3

    def read_input():
        try:
            # Avoid holding a Python buffered-reader lock while the host revokes IPC.
            pending = b""
            while chunk := os.read(incoming.fileno(), 8192):
                pending += chunk
                while b"\n" in pending:
                    line, pending = pending.split(b"\n", 1)
                    if len(line) >= MAX_LINE:
                        return
                    relay.send.emit(line + b"\n")
                if len(pending) >= MAX_LINE:
                    return
        except OSError:
            pass
        finally:
            relay.closed.emit()

    def respond():
        try:
            while sock.canReadLine():
                outgoing.write(bytes(sock.readLine()))
                outgoing.flush()
        except OSError:
            app.quit()

    sock.disconnected.connect(app.quit)
    relay.send.connect(sock.write)
    relay.closed.connect(app.quit)
    sock.readyRead.connect(respond)
    threading.Thread(target=read_input, daemon=True).start()
    code = app.exec_()
    # The reader thread stays blocked in os.read() until the parent closes stdin,
    # which can be after this adapter quits. Leaving it alive would make the
    # interpreter shutdown race with the thread and abort with 0xC0000409 on
    # Windows, so flush what the host must see and skip finalization entirely.
    try:
        outgoing.flush()
    except (OSError, ValueError):
        pass
    os._exit(code)
