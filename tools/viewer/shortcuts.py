"""
The clipboard/undo keys a thumbnail grid answers to.

Both "Seiten verwalten" (ManagePanel) and the merge preview (MergeOrderWidget)
show a grid of cards and take the same keyboard: Ctrl+A/C/V/X/Z/Y/D, Delete and
Backspace. Each used to carry its own QApplication-wide event filter for this —
same key set, same ShortcutOverride-then-KeyPress dance, same modal-dialog and
text-field guards, differing only in which methods the keys called. One class
now, parameterized by the six actions and the grid it selects on.
"""
from PyQt6.QtCore import QObject, Qt, QEvent
from PyQt6.QtWidgets import QApplication, QLineEdit, QPlainTextEdit, QTextEdit

def _action_for_key(event):
    """Use exactly the same key combinations for override and execution."""
    key, mods = event.key(), event.modifiers()
    ctrl = Qt.KeyboardModifier.ControlModifier
    shift = Qt.KeyboardModifier.ShiftModifier
    if mods == Qt.KeyboardModifier.NoModifier:
        return 'delete' if key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace) else None
    if mods == ctrl | shift and key == Qt.Key.Key_Z:
        return 'redo'
    if mods != ctrl:
        return None
    return {Qt.Key.Key_A: 'select_all', Qt.Key.Key_D: 'deselect_all',
            Qt.Key.Key_C: 'copy', Qt.Key.Key_X: 'cut', Qt.Key.Key_V: 'paste',
            Qt.Key.Key_Z: 'undo', Qt.Key.Key_Y: 'redo'}.get(key)


class ThumbGridShortcutFilter(QObject):
    """App-level Ctrl+A/C/V/X/Z/Y/D and Delete/Backspace for one grid view.

    `is_live` is called with no arguments and decides whether this filter's
    owner is the thing that should answer right now — visible, and for the
    merge view, not mid-operation. `grid` needs select_all()/deselect_all();
    `delete`/`copy`/`cut`/`paste`/`undo`/`redo` are the plain callables an
    accepted key runs.
    """

    def __init__(self, is_live, grid, delete, copy, cut, paste, undo, redo,
                 parent=None):
        super().__init__(parent)
        self._is_live = is_live
        self._grid    = grid
        self._delete, self._copy, self._cut = delete, copy, cut
        self._paste, self._undo, self._redo = paste, undo, redo

    def eventFilter(self, obj, event):
        # Never intercept while a modal dialog is open — its widgets own the keys.
        if QApplication.activeModalWidget() is not None:
            return False
        t = event.type()
        if t not in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress) or not self._is_live():
            return False
        if isinstance(QApplication.focusWidget(), (QLineEdit, QPlainTextEdit, QTextEdit)):
            return False
        action = _action_for_key(event)
        if action is None:
            return False

        # Claim ShortcutOverride so widgets don't eat our Ctrl combos.
        # MUST use accept()+return False (not return True) so Qt still dispatches
        # the subsequent KeyPress — return True eats the event entirely.
        if t == QEvent.Type.ShortcutOverride:
            if action != 'delete':
                event.accept()
            # Delete/Backspace need no override — Qt only routes a key through
            # ShortcutOverride when something has registered it as a shortcut,
            # and neither is one anywhere in this app. Ctrl+P is deliberately
            # not handled here either: it is a global QShortcut at
            # PdfViewerWidget level, and claiming it here would stop that
            # shortcut from firing while a grid is visible.
            return False

        if action in ('select_all', 'deselect_all'):
            getattr(self._grid, action)()
        else:
            getattr(self, '_' + action)()
        return True
