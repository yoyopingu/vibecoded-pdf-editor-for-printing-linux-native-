"""Conservative ownership checks for sensitive temporary documents."""
import atexit
import errno
import os
import re
import shutil
import stat
import tempfile

from tools.i18n import tr


def private_temp_dir(kind):
    """Use separate stores for different users sharing the system temp area."""
    suffix = f"_{os.geteuid()}" if hasattr(os, "geteuid") else ""
    return os.path.join(tempfile.gettempdir(), "folio_" + kind + suffix)


def check_private_dir(path, *, create=False):
    """Reject symlinks and directories accessible to other POSIX users."""
    if create:
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(tr("Unsicheres Verzeichnis für temporäre Dokumente: {p0}")
                      .format(p0=path))
    if os.name == "posix" and (info.st_uid != os.geteuid() or
                               info.st_mode & 0o077):
        raise OSError(tr("Unsichere Zugriffsrechte für temporäre Dokumente: {p0}")
                      .format(p0=path))


def owned_prefix(kind):
    """Tag new files with their creator before they become visible to a sweep."""
    return f"{kind}_p{os.getpid()}_"


def abandoned_by_dead_process(name, kind):
    """Only a tagged file whose creator is definitely gone is safe to sweep.

    A reused PID may retain an orphan longer, but must never cause a live
    process's input to be removed. Old untagged files have unknown ownership.
    """
    match = re.fullmatch(rf"{re.escape(kind)}_p([1-9][0-9]*)_[a-zA-Z0-9_-]+\.pdf", name)
    if match is None or os.name != "posix":
        return False
    pid = int(match.group(1))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError as exc:
        return exc.errno == errno.ESRCH
    except OverflowError:
        return False
    return False


_session_paths = set()


def delete_at_exit(path):
    """Remove a temporary file or folder when the application ends, not sooner.

    A copied page can outlive the tab it came from, so a document made for a tab
    has to stay readable until nothing can refer to it any more.
    """
    _session_paths.add(os.path.realpath(path))
    return path


@atexit.register
def _delete_session_paths():
    for path in _session_paths:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.unlink(path)
            except OSError:
                pass           # already gone


def is_temporary_document(path):
    """Would work saved to this file be lost? Then Save has to ask where to."""
    path = os.path.realpath(path)
    folders = {os.path.realpath(private_temp_dir(kind)) for kind in ("output", "unlocked")}
    folders |= _session_paths
    parent = path
    while parent != os.path.dirname(parent):
        if parent in folders:
            return True
        parent = os.path.dirname(parent)
    return False


def keep_copy(path):
    """A private copy of `path` as it is now, readable until the end."""
    folder = delete_at_exit(tempfile.mkdtemp(prefix="folio_kept_"))
    return shutil.copyfile(path, os.path.join(folder, os.path.basename(path)))
