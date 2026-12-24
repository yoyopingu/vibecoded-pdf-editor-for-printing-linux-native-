"""Conservative ownership checks for sensitive temporary documents."""
import errno
import os
import re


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
