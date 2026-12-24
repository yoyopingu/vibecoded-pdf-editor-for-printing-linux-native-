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
