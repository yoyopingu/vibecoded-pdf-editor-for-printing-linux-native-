"""
One app, one window: a second launch hands its files to the running
instance over a local socket instead of opening another window.
"""
import logging
import os
import time
try:
    # Imported here, not lazily: loading this extension module later — once the
    # render threads are running — can segfault inside the import machinery.
    from PyQt6.QtNetwork import QLocalServer, QLocalSocket
except ImportError:                       # QtNetwork not installed
    QLocalServer = QLocalSocket = None


_IPC_KEY = "folio_single_instance"
_IPC_TOKEN_PREFIX = "\x01token="


def _forward_to_running_instance(paths) -> bool:
    """If the app is already running, hand the files to that instance and return
    True — opening a PDF from the file manager should add a tab to the window
    that is already open, not start a second copy of the app."""
    if QLocalSocket is None:
        return False
    # The receiver has its own working directory. Newlines cannot be framed
    # by this protocol, so open such a path in this process instead.
    lines = [os.path.abspath(path) for path in paths]
    if any("\n" in path or "\r" in path for path in lines):
        return False
    sock = QLocalSocket()
    sock.connectToServer(_IPC_KEY)
    if not sock.waitForConnected(300):
        return False
    # Hand over our XDG activation token as well. The compositor gave it to
    # *this* process because the user just launched it, and it is the only thing
    # that lets the already-running instance legitimately raise itself on
    # Wayland. Sent as a control line so it can never be mistaken for a path.
    token = os.environ.get("XDG_ACTIVATION_TOKEN", "")
    if token and "\n" not in token and "\r" not in token:
        lines.insert(0, _IPC_TOKEN_PREFIX + token)
    # The final newline distinguishes an empty request from a truncated one;
    # the receiver waits for disconnect before interpreting the complete list.
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    if sock.write(payload) != len(payload):
        sock.abort()
        return False
    # Make sure the bytes have actually left this process before the socket is
    # dropped: this call is immediately followed by the launcher exiting, and an
    # unflushed message means the file never opens in the running instance.
    # (waitForBytesWritten reports False when flush already sent everything, so
    # ask bytesToWrite instead of trusting its return value.)
    sock.flush()
    deadline = time.monotonic() + 2.0
    while sock.bytesToWrite():
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0 or not sock.waitForBytesWritten(remaining):
            if sock.bytesToWrite():
                sock.abort()
                return False
    # Disconnect from this side. Waiting for the receiver to hang up first looks
    # tidier but does not work: the bytes only reach the other end's readyRead
    # once this socket closes, so waiting for a close that the receiver is
    # waiting on us for deadlocks until the timeout and the files never arrive.
    sock.disconnectFromServer()
    if sock.state() != QLocalSocket.LocalSocketState.UnconnectedState:
        sock.waitForDisconnected(1000)
    return True


def _listen_for_open_requests(win):
    """Serve the other end of the above: every later launch delivers its file
    list here and we open it in this window."""
    if QLocalServer is None:
        return None

    # The sockets we have accepted and not yet finished with.
    #
    # nextPendingConnection() hands back a QLocalSocket that C++ owns — it is
    # parented to the server, so the socket itself survives. Its *Python*
    # wrapper does not: once _serve returned, nothing referenced it, and when
    # it was collected PyQt took the connections to _read and _finish with it.
    # The socket stayed alive and the bytes still arrived; there was simply no
    # longer anything listening for them, so the launch did nothing at all.
    #
    # It reproduced about half the time in a loop, and only when a garbage
    # collection happened to land between accepting the connection and the
    # data arriving — which is why it read as an intermittent test failure for
    # a long time before it read as this.
    _open_connections = set()

    def _on_connection():
        # Drain every queued connection: two launches in quick succession (e.g.
        # double-clicking two PDFs) can land before this handler runs, and
        # taking only one per signal silently dropped the other file.
        while server.hasPendingConnections():
            _serve(server.nextPendingConnection())

    def _serve(conn):
        if conn is None: return
        _open_connections.add(conn)
        buf  = bytearray()
        def _read():
            buf.extend(bytes(conn.readAll()))

        def _finish():
            # A packet can end at any newline, including after the token or
            # an early path. Only disconnect marks the end of the whole list.
            if conn not in _open_connections:
                return  # the disconnect signal and the immediate check can overlap
            _read()
            _open_connections.discard(conn)
            conn.deleteLater()
            if not buf.endswith(b"\n"):
                return            # incomplete request
            data = bytes(buf).decode("utf-8", "replace"); buf.clear()
            token = ""
            paths = []
            for line in data.split("\n"):
                if line.startswith(_IPC_TOKEN_PREFIX):
                    token = line[len(_IPC_TOKEN_PREFIX):]
                elif line and os.path.isfile(line):
                    paths.append(line)
            # open_paths does the raising, so the window is activated exactly
            # once and with the token that came in with the files.
            win.open_paths(paths, token)

        conn.readyRead.connect(_read)
        # Let Qt reap the socket on its own event loop — deleting it while the
        # server is torn down mid-signal can take the process with it.
        conn.disconnected.connect(_finish)
        if conn.bytesAvailable():
            _read()      # data that arrived before readyRead was connected
        if conn.state() == QLocalSocket.LocalSocketState.UnconnectedState:
            _finish()    # already closed before we got here

    server = QLocalServer()
    server.newConnection.connect(_on_connection)
    if not server.listen(_IPC_KEY):
        # A second window can be needed for a filename the line protocol
        # cannot encode. Unconditionally removing the name here disconnects
        # the *first* window from future launches even though it is alive.
        probe = QLocalSocket()
        probe.connectToServer(_IPC_KEY)
        if probe.waitForConnected(300):
            probe.abort()
            return None
        # Only a refused connection is evidence of a stale socket. A timeout,
        # access error or resource shortage says nothing about listener liveness.
        if probe.error() != QLocalSocket.LocalSocketError.ConnectionRefusedError:
            logging.warning("Could not check the existing Folio listener: %s", probe.errorString())
            return None
        if not QLocalServer.removeServer(_IPC_KEY) or not server.listen(_IPC_KEY):
            logging.warning("Could not start the Folio listener: %s", server.errorString())
            return None
    win._ipc_server = server          # keep it alive with the window
    return server
