"""
Letting go of Qt objects on the thread that owns them.

A worker reports back through a QObject that was created on the GUI thread.
When the GUI side has already dropped its references — the next job pruned the
registry, the tab was closed — the worker holds the last one, and the object is
destroyed there while the GUI thread may be delivering its final signal. PyQt
then calls a slot that no longer exists, and the process dies in
QObject::event with nothing useful on the stack.

So a worker never drops the last reference. It gives the object back, and the
GUI thread destroys it.
"""
from PyQt6.QtCore import QObject, pyqtSignal

_returned = []


class _Drain(QObject):
    """Lives on the thread that imports this module, which is the GUI thread."""
    wanted = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.wanted.connect(self._drain)

    def _drain(self):
        while _returned:
            _returned.pop()


_drain = _Drain()


def give_back(holder):
    """Hand the only item of the list `holder` to the GUI thread.

    A list rather than the object, because the caller's own variable would be
    one more reference, dropped on the worker after the GUI side has let go.
    """
    _returned.append(holder.pop())
    try:
        _drain.wanted.emit()
    except RuntimeError:
        pass       # Qt is already gone; process exit releases what is left
