"""Ownership of temporary PDF sources used by background readers."""
import logging
import os
import threading

_VIEW_SNAPSHOTS: dict = {}     # model signature -> flattened temp PDF
_SNAPSHOT_PATHS: set = set()   # the values above, for "is this path one of ours?"
_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOT_LEASES: dict = {}    # path -> jobs currently reading it
_RETIRED_SNAPSHOTS: set = set()  # removed from cache, still in use
_PENDING_SNAPSHOTS: set = set()  # deletion failed; retry at shutdown


def _remember_snapshot(sig, path):
    with _SNAPSHOT_LOCK:
        _VIEW_SNAPSHOTS[sig] = path
        _PENDING_SNAPSHOTS.discard(path)
        _SNAPSHOT_PATHS.add(path)


def _forget_snapshot(sig):
    """Drop one cache entry, deferring deletion while a job reads it."""
    with _SNAPSHOT_LOCK:
        path = _VIEW_SNAPSHOTS.pop(sig, None)
        if path is not None:
            _SNAPSHOT_PATHS.discard(path)
            if _SNAPSHOT_LEASES.get(path, 0):
                _RETIRED_SNAPSHOTS.add(path)
            else:
                _remove_snapshot(path)
    return path


def _remove_snapshot(path):
    """Remove a snapshot while holding _SNAPSHOT_LOCK, or retain it to retry."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        _PENDING_SNAPSHOTS.add(path)
        logging.debug("could not remove the view snapshot %s", path, exc_info=True)
        return
    _PENDING_SNAPSHOTS.discard(path)


def _retry_snapshot_removals():
    with _SNAPSHOT_LOCK:
        for path in tuple(_PENDING_SNAPSHOTS):
            _remove_snapshot(path)


def _lease_snapshots(paths, *, require_existing=True):
    """Keep managed inputs alive until a job finishes, even after tab closure."""
    unique = tuple(dict.fromkeys(paths))
    with _SNAPSHOT_LOCK:
        if require_existing:
            for path in unique:
                if not os.path.isfile(path):
                    raise FileNotFoundError(path)
        leased = tuple(path for path in unique
                       if path in _SNAPSHOT_PATHS or path in _RETIRED_SNAPSHOTS)
        for path in leased:
            _SNAPSHOT_LEASES[path] = _SNAPSHOT_LEASES.get(path, 0) + 1
    return leased


def _release_snapshots(paths):
    with _SNAPSHOT_LOCK:
        for path in paths:
            count = _SNAPSHOT_LEASES[path] - 1
            if count:
                _SNAPSHOT_LEASES[path] = count
            else:
                del _SNAPSHOT_LEASES[path]
                if path in _RETIRED_SNAPSHOTS:
                    _RETIRED_SNAPSHOTS.remove(path)
                    _remove_snapshot(path)


def _lease_source_paths(paths, *, require_existing=True):
    """Lease both flattened views and decrypted inputs used by a reader."""
    from tools.pdf_access import lease_unlocked_copies
    paths = tuple(paths)
    snapshots = _lease_snapshots(paths, require_existing=require_existing)
    try:
        unlocked = lease_unlocked_copies(paths, require_existing=require_existing)
    except Exception:
        _release_snapshots(snapshots)
        raise
    return snapshots, unlocked


def _release_source_paths(leases):
    from tools.pdf_access import release_unlocked_copies
    snapshots, unlocked = leases
    _release_snapshots(snapshots)
    release_unlocked_copies(unlocked)


