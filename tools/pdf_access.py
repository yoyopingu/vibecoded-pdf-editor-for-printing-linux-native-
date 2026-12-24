"""
Getting into a PDF that has a password on it.

"Password-protected" covers two different files, and this application treated
them as one and refused both.

Most of them are *restricted*: the owner set a password to stop copying or
printing and left the user password empty. Every viewer opens those — pikepdf
and pdfium open one with no password at all, which is how Acrobat, Evince and
a browser all show it without ever asking. This app checked
``PdfReader.is_encrypted``, which is true for both kinds, and turned them away
at the door.

The rest are *locked*: there is a real user password and nothing can read a
page without it. Those are the ones worth asking about, and now the app does —
once, with an explanation of what it needs and why.

Unlocking writes a decrypted copy to the temp directory and works on that.
Threading a password through the render cache, the tool panels and the print
path instead would put it in a dozen places that have no business knowing it,
and the copy is what "unlock" means to the person who typed the password. It
lives in the same temp directory as the flattened views and the print subsets,
and goes the same way.
"""
import logging
import os
import tempfile
import threading

from tools.i18n import tr
from tools.temp_ownership import (abandoned_by_dead_process, check_private_dir,
                                  owned_prefix, private_temp_dir)


def encryption_state(path):
    """One of "open", "restricted" or "locked".

    "restricted" is encrypted but readable — an owner password with no user
    password. "locked" needs a password before any page can be read. Anything
    unreadable for another reason answers "open", so the caller's own error
    handling reports it rather than this claiming a password problem.
    """
    try:
        from pypdf import PdfReader
        with PdfReader(path, strict=False) as reader:
            if not reader.is_encrypted:
                return "open"
            # A non-zero PasswordType means the empty password was accepted, as
            # either the user or the owner. That is the restricted case.
            return "restricted" if reader.decrypt("") else "locked"
    except Exception:
        logging.debug("could not read the encryption state of %s", path,
                      exc_info=True)
        return "open"


def is_locked(path):
    """Does this file need a password before anything can read it?"""
    return encryption_state(path) == "locked"


_UNLOCKED_COPIES: set = set()   # decrypted files this run wrote
_UNLOCKED_LOCK = threading.Lock()
_UNLOCKED_LEASES: dict = {}
_UNLOCKED_RETIRED: set = set()
_UNLOCKED_RETAINED: set = set()


def unlocked_dir():
    """Where decrypted copies live."""
    return private_temp_dir("unlocked")


def unlock_to_temp(path, password):
    """Write a decrypted copy of `path` and return where it went.

    Raises if the password is wrong — pikepdf's own PasswordError, which the
    caller turns into another attempt.

    The copy is the document without the protection its owner put on it, so
    it is written readable only by the user running the application and is
    deleted when the tab closes and its readers finish, or when the application
    quits if copied pages still refer to it. It used to be
    written with whatever the umask gave — 0644 on this machine — into a
    directory every account on the machine can read, and then left there for
    good: a customer's protected file, unprotected, on the counter's shared
    computer long after the job was done.
    """
    import pikepdf
    out_dir = unlocked_dir()
    check_private_dir(out_dir, create=True)
    # Keep the 0600 file descriptor for the whole write. Saving by pathname
    # could replace the file before a later chmod and briefly expose bytes.
    fd, dest = tempfile.mkstemp(prefix=owned_prefix("unlocked"), suffix=".pdf", dir=out_dir)
    try:
        with os.fdopen(fd, "w+b") as stream:
            with pikepdf.open(path, password=password) as pdf:
                pdf.save(stream)
    except Exception:
        # A failed write can still contain decrypted pages. Register before
        # deletion so a transient removal error is retried at shutdown.
        with _UNLOCKED_LOCK:
            _UNLOCKED_COPIES.add(dest)
            _remove_unlocked_copy(dest)
        raise
    with _UNLOCKED_LOCK:
        _UNLOCKED_COPIES.add(dest)
    return dest


def lease_unlocked_copies(paths, *, require_existing=True):
    """Keep decrypted inputs until their background readers actually finish."""
    with _UNLOCKED_LOCK:
        unique = tuple(dict.fromkeys(paths))
        if require_existing:
            for path in unique:
                if not os.path.isfile(path):
                    raise FileNotFoundError(path)
        leased = tuple(path for path in unique if path in _UNLOCKED_COPIES)
        for path in leased:
            _UNLOCKED_LEASES[path] = _UNLOCKED_LEASES.get(path, 0) + 1
        return leased


def submit_with_unlocked_sources(submitter, work, paths, **kwargs):
    """Keep decrypted sources alive until a submitted job leaves its worker.

    Missing ordinary files remain the worker's responsibility: callers such
    as print preview report errors per page rather than rejecting a whole job.
    """
    leases = lease_unlocked_copies(paths, require_existing=False)
    cleanup = kwargs.pop("on_cleanup", None)

    def finish():
        try:
            if cleanup is not None:
                cleanup()
        finally:
            release_unlocked_copies(leases)

    try:
        return submitter(work, on_cleanup=finish, **kwargs)
    except Exception:
        release_unlocked_copies(leases)
        raise


def retain_unlocked_copy(path):
    """A copied page may survive in another model or undo history until exit."""
    with _UNLOCKED_LOCK:
        if path in _UNLOCKED_COPIES:
            _UNLOCKED_RETAINED.add(path)


def _remove_unlocked_copy(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logging.debug("could not remove the decrypted copy %s", path,
                      exc_info=True)
        return  # Keep ownership so shutdown can retry a transient failure.
    _UNLOCKED_COPIES.discard(path)
    _UNLOCKED_RETIRED.discard(path)


def release_unlocked_copies(paths):
    with _UNLOCKED_LOCK:
        for path in paths:
            count = _UNLOCKED_LEASES[path] - 1
            if count:
                _UNLOCKED_LEASES[path] = count
            else:
                del _UNLOCKED_LEASES[path]
                if path in _UNLOCKED_RETIRED and path not in _UNLOCKED_RETAINED:
                    _remove_unlocked_copy(path)


def discard_unlocked_copy(path):
    """Retire a decrypted copy, deleting it after its final reader."""
    with _UNLOCKED_LOCK:
        if path not in _UNLOCKED_COPIES:
            return
        if _UNLOCKED_LEASES.get(path) or path in _UNLOCKED_RETAINED:
            _UNLOCKED_RETIRED.add(path)
        else:
            _remove_unlocked_copy(path)


def discard_all_unlocked_copies():
    """Retire every copy at shutdown; a running reader still keeps its input."""
    with _UNLOCKED_LOCK:
        _UNLOCKED_RETAINED.clear()
        for path in list(_UNLOCKED_COPIES):
            if _UNLOCKED_LEASES.get(path):
                _UNLOCKED_RETIRED.add(path)
            else:
                _remove_unlocked_copy(path)


def sweep_orphan_unlocked_copies():
    """Remove tagged decrypted copies only when their owning process is gone."""
    try:
        directory = unlocked_dir()
        check_private_dir(directory)
        for name in os.listdir(directory):
            if not abandoned_by_dead_process(name, "unlocked"):
                continue
            path = os.path.join(directory, name)
            if path in _UNLOCKED_COPIES:
                continue        # this run is using it
            try:
                os.remove(path)
            except OSError:
                logging.debug("could not sweep %s", path, exc_info=True)
    except FileNotFoundError:
        pass                    # nothing has ever been unlocked
    except Exception:
        logging.debug("could not sweep the decrypted copies", exc_info=True)


def ask_password(path, parent=None):
    """Ask for the password to `path`. Returns it, or None if cancelled.

    Says what it is asking for and why, because "Password:" over a text box on
    a file the user may not remember protecting is not a question anyone can
    answer confidently.
    """
    from PyQt6.QtWidgets import QInputDialog, QLineEdit
    text, ok = QInputDialog.getText(
        parent,
        tr("Passwort erforderlich"),
        tr('„{p0}“ ist mit einem Passwort geschützt.\n\n'
           'Ohne das Passwort lässt sich die Datei nicht anzeigen oder '
           'bearbeiten. Es wird nur zum Entsperren verwendet und nicht '
           'gespeichert.').format(p0=os.path.basename(path)),
        QLineEdit.EchoMode.Password)
    return text if ok else None


def ensure_openable(path, parent=None):
    """The path to work with, asking for a password only if one is needed.

    Returns `path` unchanged for a file that opens — including a restricted
    one, which every other viewer opens too. For a locked file, asks and
    returns the decrypted copy. Returns None if the user cancels, which means
    "do nothing", not "something failed".
    """
    if not is_locked(path):
        return path

    import pikepdf
    from PyQt6.QtWidgets import QMessageBox
    while True:
        password = ask_password(path, parent)
        if password is None:
            return None
        try:
            return unlock_to_temp(path, password)
        except pikepdf.PasswordError:
            again = QMessageBox.question(
                parent, tr("Passwort falsch"),
                tr("Das Passwort wurde nicht akzeptiert. Erneut versuchen?"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes)
            if again != QMessageBox.StandardButton.Yes:
                return None
        except Exception as exc:
            # Disk and parsing failures are not incorrect passwords. Retrying
            # the prompt cannot fix them and hides the actionable error.
            logging.exception("unlocking %s failed", path)
            QMessageBox.critical(
                parent, tr("Datei konnte nicht geoeffnet werden"),
                tr('{p0}\n\n{p1}').format(p0=os.path.basename(path), p1=exc))
            return None
