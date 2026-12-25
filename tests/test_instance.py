"""Forwarding must not lose files when socket transmission fails."""
import os
from unittest.mock import patch

from tools.shell import instance


class _Socket:
    class LocalSocketState:
        UnconnectedState = 0

    def __init__(self, *, written=None, waits=(), pending=0):
        self.written = written
        self.waits = list(waits)
        self.pending = pending
        self.payload = None
        self.aborted = False
        self.disconnected = False

    def connectToServer(self, _key):
        pass

    def waitForConnected(self, _timeout):
        return True

    def write(self, payload):
        self.payload = payload
        return len(payload) if self.written is None else self.written

    def flush(self):
        pass

    def bytesToWrite(self):
        return self.pending

    def waitForBytesWritten(self, _timeout):
        ok, self.pending = self.waits.pop(0)
        return ok

    def abort(self):
        self.aborted = True

    def disconnectFromServer(self):
        self.disconnected = True

    def state(self):
        return self.LocalSocketState.UnconnectedState


def test_forwarding_makes_relative_paths_absolute_and_waits_for_all_bytes():
    sock = _Socket(pending=10, waits=[(True, 4), (True, 0)])
    with patch.object(instance, "QLocalSocket", return_value=sock) as socket, \
         patch.dict(os.environ, {"XDG_ACTIVATION_TOKEN": ""}):
        socket.LocalSocketState = _Socket.LocalSocketState
        assert instance._forward_to_running_instance(["relative.pdf"])
    assert sock.payload == (os.path.abspath("relative.pdf") + "\n").encode()
    assert sock.disconnected and not sock.aborted


def test_failed_or_incomplete_writes_do_not_claim_success():
    for sock in (_Socket(written=-1), _Socket(pending=4, waits=[(False, 4)])):
        with patch.object(instance, "QLocalSocket", return_value=sock):
            assert not instance._forward_to_running_instance(["example.pdf"])
        assert sock.aborted and not sock.disconnected


def test_unframeable_filenames_are_not_sent_as_other_paths():
    with patch.object(instance, "QLocalSocket") as socket:
        assert not instance._forward_to_running_instance(["one\ntwo.pdf"])
        assert not socket.called


def test_new_window_does_not_remove_a_live_or_uncertain_listener():
    from types import SimpleNamespace

    for connected, error in ((True, None), (False, 'timeout')):
        server = SimpleNamespace(newConnection=SimpleNamespace(connect=lambda _slot: None),
                                 listen=lambda _key: False)
        probe = SimpleNamespace(connectToServer=lambda _key: None,
                                waitForConnected=lambda _timeout: connected,
                                abort=lambda: None, error=lambda: error,
                                errorString=lambda: 'timeout')
        with patch.object(instance, 'QLocalServer', return_value=server) as server_type, \
             patch.object(instance, 'QLocalSocket', return_value=probe) as socket_type:
            socket_type.LocalSocketError.ConnectionRefusedError = 'refused'
            assert instance._listen_for_open_requests(SimpleNamespace()) is None
            server_type.removeServer.assert_not_called()


def test_refused_stale_listener_is_removed_before_retrying():
    from types import SimpleNamespace

    attempts = []
    server = SimpleNamespace(newConnection=SimpleNamespace(connect=lambda _slot: None),
                             listen=lambda _key: attempts.append(None) or len(attempts) == 2,
                             errorString=lambda: 'listen failed')
    probe = SimpleNamespace(connectToServer=lambda _key: None,
                            waitForConnected=lambda _timeout: False,
                            error=lambda: 'refused')
    win = SimpleNamespace()
    with patch.object(instance, 'QLocalServer', return_value=server) as server_type, \
         patch.object(instance, 'QLocalSocket', return_value=probe) as socket_type:
        server_type.removeServer.return_value = True
        socket_type.LocalSocketError.ConnectionRefusedError = 'refused'
        assert instance._listen_for_open_requests(win) is server
        server_type.removeServer.assert_called_once_with(instance._IPC_KEY)
    assert len(attempts) == 2 and win._ipc_server is server


def test_second_listener_keeps_first_listener_reachable():
    import socket
    import tempfile
    from types import SimpleNamespace
    from PyQt6.QtNetwork import QLocalSocket
    from tests.support import _app

    if not hasattr(socket, 'AF_UNIX'):
        return 'SKIP (local sockets unavailable)'
    with tempfile.TemporaryDirectory() as directory:
        key = os.path.join(directory, 'listener.sock')
        # Some CI sandboxes disallow AF_UNIX bind even inside a private temp
        # directory; the mock tests above still exercise the decision paths.
        try:
            with socket.socket(socket.AF_UNIX) as trial:
                trial.bind(os.path.join(directory, 'trial.sock'))
        except PermissionError:
            return 'SKIP (sandbox forbids local socket binding)'
        first = SimpleNamespace(open_paths=lambda *_args: None)
        second = SimpleNamespace(open_paths=lambda *_args: None)
        with patch.object(instance, '_IPC_KEY', key):
            server = instance._listen_for_open_requests(first)
            try:
                assert server is not None and server.isListening()
                assert instance._listen_for_open_requests(second) is None
                probe = QLocalSocket()
                probe.connectToServer(key)
                assert probe.waitForConnected(1000)
                probe.abort()
                _app.processEvents()
            finally:
                if server is not None:
                    server.close()


def test_stale_local_socket_can_be_reclaimed():
    import socket
    import tempfile
    from types import SimpleNamespace

    if os.name != 'posix':
        return
    with tempfile.TemporaryDirectory() as directory:
        key = os.path.join(directory, 'stale.sock')
        try:
            with socket.socket(socket.AF_UNIX) as old:
                old.bind(key)
        except PermissionError:
            return 'SKIP (sandbox forbids local socket binding)'
        with patch.object(instance, '_IPC_KEY', key):
            server = instance._listen_for_open_requests(SimpleNamespace())
            try:
                assert server is not None and server.isListening()
            finally:
                if server is not None:
                    server.close()
