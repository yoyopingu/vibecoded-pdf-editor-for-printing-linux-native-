"""Thumbnail tasks that retain managed PDF inputs while the queue uses them."""
from tools._base import _lease_source_paths, _release_source_paths
from tools.render.queue import _ThumbTask


class LeasedThumbTask(_ThumbTask):
    """Keep inputs alive until a render finishes or is dropped from the queue."""

    def __init__(self, gen, cidx, path, pidx, rot, render_w, signals):
        super().__init__(gen, cidx, path, pidx, rot, render_w, signals)
        try:
            self._source_lease = _lease_source_paths((path,))
        except FileNotFoundError:
            # The renderer already supplies a placeholder for a vanished file.
            # A missing input has no live managed file left to retain.
            self._source_lease = ((), ())

    def _queue_discard(self):
        lease, self._source_lease = self._source_lease, ((), ())
        _release_source_paths(lease)

    def run(self):
        try:
            super().run()
        finally:
            self._queue_discard()
