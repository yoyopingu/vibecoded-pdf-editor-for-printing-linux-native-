"""Render tasks that retain temporary PDF sources until the queue is done."""
from tools.render.queue import (_PageRenderTask, _RegionRenderTask, _ThumbTask,
                                _WindowRenderTask)
from tools.source_lifetime import _lease_source_paths, _release_source_paths


class _LeasedSource:
    """Keep the input through execution or until a queued task is discarded."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Renderers handle missing ordinary files themselves. Avoid redundant
        # filesystem checks for every visible card and pre-render request.
        self._source_lease = _lease_source_paths((self._path,), require_existing=False)

    def _queue_discard(self):
        lease, self._source_lease = self._source_lease, ((), ())
        _release_source_paths(lease)

    def run(self):
        try:
            super().run()
        finally:
            self._queue_discard()


class LeasedThumbTask(_LeasedSource, _ThumbTask):
    pass


class LeasedPageTask(_LeasedSource, _PageRenderTask):
    pass


class LeasedRegionTask(_LeasedSource, _RegionRenderTask):
    pass


class LeasedWindowTask(_LeasedSource, _WindowRenderTask):
    pass
