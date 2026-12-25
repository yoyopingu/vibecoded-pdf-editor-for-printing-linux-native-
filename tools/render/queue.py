"""
One thread, and what it renders next.

Everything the viewer wants drawn is submitted here as a task with a priority:

    0  the page or Page Manager cards on screen — the user is watching
    1  other thumbnail requests
    2  pre-renders of pages they might turn to

One worker, not a pool, because pdfium is serialised process-wide anyway (see
tools/render/document_cache.py) — and because this queue can do two things a
QThreadPool cannot: preempt the task that is *running* when a page turn arrives,
and drop every queued pre-render in one pass. The reasoning is written out at
_RenderQueue itself.

The tasks are here too: a thumbnail, a whole page, and the window of a page at a
zoom too deep to render whole. All three check for cancellation while they run,
so a render nobody wants any more stops in single-digit milliseconds rather than
holding the thread and the pdfium lock until it finishes.
"""
import atexit, threading, heapq, logging
from PyQt6.QtCore import Qt, pyqtSignal, QObject
from PyQt6.QtGui import QImage
from tools.gui_release import give_back
from tools.pagebox import is_quarter_turned
from tools.render.caches import _FullPageCache, _ThumbnailCache
from tools.render.document_cache import _stat_key, close_all
from tools.render.images import (MAX_RENDER_PX, _SCALE_EPS, _error_placeholder,
                                 _good_enough, _render_image)
from tools.render.raster import render_window
from tools.render.region import (page_chars, page_px_size, page_size_pt,
                                 render_region, target_scale)


def _retry_scale(scale):
    """Half the scale, for a second attempt at a render that failed.

    A render returns nothing for two very different reasons: it was cancelled
    because a newer one is coming, or it failed. The first is routine and
    correct to abandon. The second means nothing else is going to ask for this
    page — so abandoning it leaves the page blank for as long as it is on
    screen, which is exactly what "the biggest page sometimes will not render"
    looks like from the outside.

    Halving is the retry that has a chance of working: the failure that a big
    page hits and a small one does not is a bitmap that could not be allocated.
    """
    return max(0.01, scale * 0.5)


def _thumb_render_width(width, cap=2400):
    """Round a wanted thumbnail width up onto a coarse ladder.

    Thumbnail widths are derived from the window's, so they change by a pixel
    at a time as it is dragged — and every distinct width is a separate cache
    key. Rounding up to a step means a resize lands on a width already rendered
    and gets shrunk to fit (see _ThumbnailCache.get_at_least) instead of walking
    the page's drawing again, which on a heavy page is over a second per card.
    Up, never down, so the cached image is never stretched.
    """
    step = 128
    return min(int(cap), max(step, -(-int(width) // step) * step))


class _ThumbSignals(QObject):
    ready = pyqtSignal(int, int, QImage)   # generation, card_idx, image


class _ThumbTask:
    """Renders one thumbnail, submitted to _RenderQueue."""
    def __init__(self, gen, cidx, path, pidx, rot, render_w, signals):
        self._gen, self._cidx   = gen, cidx
        self._path, self._pidx  = path, pidx
        self._rot, self._w      = rot, render_w
        self._signals           = signals
        self._active            = True
        self.failed             = False    # ran, and the page cannot be drawn

    def cancel(self): self._active = False

    def run(self):
        if not self._active:
            return
        key = (self._path, self._pidx, self._rot, self._w)
        # Use a fresh revision for every cache candidate and the new render.
        # The short stat TTL used by UI lookups may still describe an old file.
        revision = _stat_key(self._path)
        img = _ThumbnailCache.get(key, revision=revision)
        if img is None:
            # A save can replace the source while PDFium is rendering. Cache
            # the pixels under the revision we started with, not the new file.
            # Requests use the source width, but cached images are compared
            # across their displayed width, which becomes the height at 90°.
            width = self._w
            if is_quarter_turned(self._rot):
                try:
                    pw, ph = page_size_pt(self._path, self._pidx)
                    width = max(1, round(self._w * ph / pw))
                except Exception:
                    # _render_image supplies the numbered error placeholder.
                    width = None
            # Anything already rendered at this width or wider is a better
            # source than pdfium: shrinking it is supersampling, and rendering
            # again costs a full walk of the page's drawing whatever size the
            # result is. See _ThumbnailCache.get_at_least.
            bigger = None if width is None else (
                _ThumbnailCache.get_at_least(self._path, self._pidx, self._rot, width,
                                             revision=revision)
                or _FullPageCache.get_at_least(self._path, self._pidx, self._rot, width,
                                               revision=revision))
            if bigger is not None:
                img = bigger.scaledToWidth(
                    width, Qt.TransformationMode.SmoothTransformation)
            else:
                img = _render_image(self._path, self._pidx, self._w, self._rot,
                                    should_cancel=lambda: not self._active,
                                    placeholder=False)
            if img is None:
                self.failed = self._active      # otherwise it was cancelled
                if self._active and self._signals is not None:
                    # A failed render needs a visible stand-in, but caching it
                    # would prevent a later request from retrying the page.
                    self._signals.ready.emit(
                        self._gen, self._cidx, _error_placeholder(self._pidx, self._w))
                self._active = False
                return
            if self._active:
                _ThumbnailCache.put(key, img, revision=revision)
        if self._active and self._signals is not None:
            self._signals.ready.emit(self._gen, self._cidx, img)
        self._active = False   # mark as done so _maybe_schedule can prune it


class _RenderQueue:
    def __init__(self):
        self._heap    = []
        self._seq     = 0
        self._lock    = threading.Lock()
        self._cond    = threading.Condition(self._lock)
        self._running = None
        self._stop    = False
        self._thread  = threading.Thread(target=self._loop, daemon=True,
                                         name="Folio-Render")
        self._thread.start()

    def submit(self, task, priority: int = 1):
        with self._cond:
            if self._stop:
                rejected = True
            else:
                rejected = False
                self._seq += 1
                task._priority = priority
                heapq.heappush(self._heap, (priority, self._seq, task))
                # P0 preempts speculative work so the user need not wait.
                if priority == 0 and self._running is not None:
                    if getattr(self._running, '_priority', 0) > 0:
                        self._running.cancel()
                self._cond.notify()
        if rejected:
            self._cancel_and_discard(task)

    def cancel_queued(self, min_priority: int):
        """Cancel all not-yet-started tasks at >= min_priority and remove them from the queue."""
        dropped = []
        with self._cond:
            kept = []
            for entry in self._heap:
                if entry[0] < min_priority:
                    kept.append(entry)
                else:
                    dropped.append(entry[2])
            self._heap = kept
            heapq.heapify(self._heap)
        for task in dropped:
            self._cancel_and_discard(task)

    def shutdown(self, timeout: float = 2.0):
        """Stop the worker and drop every pending task. Idempotent."""
        with self._cond:
            self._stop = True
            dropped = [task for _, _, task in self._heap]
            self._heap.clear()
            if self._running is not None:
                try: self._running.cancel()
                except Exception: pass   # same: the queue is being cleared either way
            self._cond.notify_all()
        for task in dropped:
            self._cancel_and_discard(task)
        if self._thread.is_alive():
            self._thread.join(timeout)

    @classmethod
    def _cancel_and_discard(cls, task):
        # Other views retain task references to avoid scheduling duplicates.
        try:
            task.cancel()
        except Exception:
            logging.exception("RenderQueue task cancellation failed")
        cls._discard(task)

    @staticmethod
    def _discard(task):
        # A dropped task never reaches run(), where its resources are normally
        # released. Run cleanup outside the queue lock: it can release a file
        # lease and perform filesystem I/O. Running tasks keep theirs until run
        # returns.
        cleanup = getattr(task, "_queue_discard", None)
        if cleanup is not None:
            try: cleanup()
            except Exception: logging.exception("RenderQueue task cleanup failed")

    def _loop(self):
        while True:
            with self._cond:
                while not self._heap and not self._stop:
                    self._cond.wait()
                if self._stop:
                    return
                holder = [heapq.heappop(self._heap)[2]]
                self._running = holder[0]     # set while lock is held
            try:
                holder[0].run()
            except Exception:
                logging.exception("RenderQueue task error")
                # Views retain task objects to suppress duplicate requests. A
                # task that raised must no longer look active, or it can block
                # every later attempt to render that page.
                try:
                    holder[0].cancel()
                except Exception:
                    logging.exception("RenderQueue task cancellation failed")
            finally:
                with self._cond:
                    self._running = None      # clear while lock is held
                # The view that asked may be closed by now. Its signal object
                # must not die on this thread together with the task.
                give_back(holder)


_render_queue = _RenderQueue()


def shutdown_render_queue(timeout: float = 2.0):
    """Stop the background render thread before the widget tree is torn down.

    The worker emits Qt signals (``_ThumbSignals`` / ``_PageSignals``) at the
    end of every task. main() deletes the window on the way out, so request
    cancellation and wait before teardown to reduce late signal delivery.

    Wired to QApplication.aboutToQuit, which runs before app.exec() returns,
    and registered with atexit as a backstop for anything that exits without an
    event loop (tests, scripts). The join is bounded: a blocked render can
    outlive this function and still overlap widget teardown.
    """
    try:
        _render_queue.shutdown(timeout)
    except Exception:
        pass          # never let shutdown noise mask the real exit path
    try:
        # Ask pool jobs to stop before the window is deleted. This wait is
        # bounded too, so it cannot guarantee a blocked worker has exited.
        # int() matters: waitForDone takes milliseconds as an int, and a float
        # raised a TypeError that the except below swallowed — shutdown quietly
        # cancelled nothing at all until a test went looking.
        from tools.jobs import cancel_all
        wait_ms = max(100, int(timeout * 1000))
        cancel_all(wait_ms)
    except Exception:
        logging.exception("shutdown: cancelling background jobs failed")
    try:
        # Retire cached documents after the bounded waits. Handle ownership
        # keeps a document in use alive until its last reader releases it.
        close_all()
    except Exception:
        logging.exception("shutdown: closing cached documents failed")


# The backstop for anything that exits without an event loop — tests, scripts.
# main() also wires this to QApplication.aboutToQuit, which runs first and is
# what makes shutdown deterministic; this only has to catch the rest. It used
# to sit in tools/page_viewer.py, a long way from the function it registers.
atexit.register(shutdown_render_queue)


class _PageSignals(QObject):
    dimensions = pyqtSignal(int, float, float)
    ready = pyqtSignal(int, QImage, int, int, float, float, float, list, bool)


class _RegionSignals(QObject):
    ready = pyqtSignal(int, QImage, int, int, float, list)


class _RegionRenderTask:
    """Renders the part of a page that is on screen, at the exact zoom.

    Used instead of _PageRenderTask once the whole page at this zoom would be a
    bigger bitmap than MAX_RENDER_PX allows. Cost and memory are set by the size
    of the window, not by the zoom, which is what lets the zoom go as deep as
    the user likes.
    """
    def __init__(self, gen, path, orig, rot, scale, rect, signals):
        self._gen    = gen
        self._path   = path
        self._orig   = orig
        self._rot    = rot
        self._scale  = scale
        self._rect   = rect          # (px0, py0, w, h) in displayed page pixels
        self._sig    = signals
        self._active = True

    def cancel(self): self._active = False

    def run(self):
        if not self._active:
            return
        try:
            px0, py0, w, h = self._rect
            # The cancel is checked between render slices, so a window this
            # task no longer wants is abandoned in single-digit milliseconds
            # rather than after the whole thing has been drawn.
            img = render_region(self._path, self._orig, self._scale,
                                px0, py0, w, h, self._rot,
                                should_cancel=lambda: not self._active)
            if img is None and self._active:
                # As in _PageRenderTask: cancelled is routine, failed is not.
                # A window that fails is one nobody will ask for again.
                logging.warning("region render failed for %s page %s; retrying",
                                self._path, self._orig)
                img = render_region(self._path, self._orig, self._scale,
                                    px0, py0, w, h, self._rot,
                                    should_cancel=lambda: not self._active)
                if img is None:
                    logging.error("region render failed twice for %s page %s",
                                  self._path, self._orig)
            if img is None or not self._active:
                return
            try:
                chars = page_chars(self._path, self._orig, self._scale, self._rot)
            except Exception:
                chars = []
            if self._sig is not None and self._active:
                self._sig.ready.emit(self._gen, img, int(px0), int(py0),
                                     self._scale, chars)
        except Exception:
            logging.exception("region render failed")
        finally:
            self._active = False


class _WindowSignals(QObject):
    ready = pyqtSignal(object, object)     # request key, QImage or None


class _WindowRenderTask:
    """Renders `rect` of a page that measures `size` pixels on screen.

    For output sheets, which place a page by its pixel size — and may stretch it
    by a different amount on each axis, so a single scale cannot describe it.
    """
    def __init__(self, key, path, orig, rot, size, rect, signals):
        self._key    = key
        self._path   = path
        self._orig   = orig
        self._rot    = rot
        self._size   = size
        self._rect   = rect
        self._sig    = signals
        self._active = True

    def cancel(self): self._active = False

    def run(self):
        if not self._active:
            return
        img = render_window(self._path, self._orig, *self._size, self._rect,
                            rotation=self._rot,
                            should_cancel=lambda: not self._active)
        if self._active:
            self._sig.ready.emit(self._key, img)
        self._active = False


def _target_scale(avail_w, avail_h, zoom, page_w_pt, page_h_pt, fallback=1.0):
    """The scale to *display* this page at, with MAX_RENDER_PX applied.

    The arithmetic is region.target_scale; this supplies the cap. Two callers
    that disagree about the scale re-render forever, so there is one of it.
    """
    return target_scale(avail_w, avail_h, zoom, page_w_pt, page_h_pt,
                        MAX_RENDER_PX, fallback)


class _PageRenderTask:
    """Renders the full single-page view, submitted to _RenderQueue.

    When signals=None the task runs in pre-render mode: renders and stores
    the result in _FullPageCache but emits nothing, warming the cache.
    """
    def __init__(self, gen, path, orig, rot, avail_w, avail_h, zoom,
                 signals=None, stand_in_shown=False):
        self._gen    = gen
        self._path   = path
        self._orig   = orig
        self._rot    = rot
        self._aw     = avail_w
        self._ah     = avail_h
        self._zoom   = zoom
        self._sig    = signals   # None → pre-render (cache-only) mode
        self._active = True
        # The caller already put the scaled cache entry on screen and is only
        # waiting for the real render. Emitting the same stand-in again from
        # here would repeat a smooth scale of a multi-megapixel image on the
        # render thread — and delay the render the caller is waiting for by
        # exactly as long as that takes.
        self._stand_in_shown = stand_in_shown

    def cancel(self): self._active = False

    def target_scale(self, page_w_pt, page_h_pt, fallback=1.0):
        """Pixels per point this page should be rendered at, cap included."""
        return _target_scale(self._aw, self._ah, self._zoom,
                             page_w_pt, page_h_pt, fallback)

    def _emit(self, img, pw, ph, scale, chars, provisional):
        if self._sig is None or not self._active:
            return
        off_x = int(max(0.0, (self._aw - img.width())  / 2.0))
        off_y = int(max(0.0, (self._ah - img.height()) / 2.0))
        self._sig.ready.emit(self._gen, img, off_x, off_y,
                             pw, ph, scale, chars, provisional)

    def run(self):
        if not self._active:
            return

        # ── Anything cached is a stand-in, never the answer ────────────────────
        # Qt-scaling a render made at a different zoom is interpolation, and the
        # user must not be left looking at interpolated pixels. So a cached image
        # is emitted immediately — flagged provisional — purely so the view has
        # something sharp-ish to show, and then this falls through and renders
        # the page properly at the scale actually being asked for.
        #
        # There used to be a threshold here: anything within 1.45x of the cached
        # scale was declared "good enough" and no real render ever happened. That
        # band is exactly where the blurring lived.
        revision = _stat_key(self._path)
        cached = _FullPageCache.get(self._path, self._orig, self._rot,
                                    self._aw, self._ah, revision=revision)
        if cached is not None:
            img, pw, ph, cached_scale, raw_chars = cached
            if self._sig is None:
                return           # pre-render mode: the cache is already warm
            wanted = self.target_scale(pw, ph, cached_scale)
            ratio  = wanted / cached_scale if cached_scale > 0 else 1.0
            if _good_enough(cached_scale, wanted):
                # Rendered at this scale or finer: shrinking it is as sharp as
                # rendering again, so this is the final image, not a stand-in.
                if abs(ratio - 1.0) > _SCALE_EPS:
                    img = img.scaled(max(1, int(img.width()  * ratio)),
                                     max(1, int(img.height() * ratio)),
                                     Qt.AspectRatioMode.IgnoreAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
                    raw_chars = [(ch, x*ratio, y*ratio, x2*ratio, y2*ratio)
                                 for ch, x, y, x2, y2 in raw_chars]
                self._emit(img, pw, ph, wanted, raw_chars, False)
                return
            if not self._stand_in_shown:
                self._emit(
                    img.scaled(max(1, int(img.width()  * ratio)),
                               max(1, int(img.height() * ratio)),
                               Qt.AspectRatioMode.IgnoreAspectRatio,
                               Qt.TransformationMode.SmoothTransformation),
                    pw, ph, wanted,
                    [(ch, x*ratio, y*ratio, x2*ratio, y2*ratio)
                     for ch, x, y, x2, y2 in raw_chars],
                    True)
            # …and on to the real render.

        # Geometry, pixels and text extraction may span a file replacement.
        # Never label their result as belonging to a later revision.
        try:
            raw_w_pt, raw_h_pt = page_size_pt(self._path, self._orig)
            # The bitmap comes out of pdfium already turned by self._rot, so a
            # quarter turn swaps the page's width and height. Everything
            # downstream — the fit, the zoom percentage, the "Masse" readout —
            # has to see the page as it ends up on screen, not as it sits in the
            # file. It used to be told the original dimensions, so a page turned
            # 90° was fitted into a portrait box and still measured as portrait.
            quarter = self._rot % 180 == 90
            page_w_pt, page_h_pt = ((raw_h_pt, raw_w_pt) if quarter
                                    else (raw_w_pt, raw_h_pt))
            # Geometry is cheap once the page is open. Deliver it before the
            # complex content render so a cold numbered sheet gets its true
            # aspect ratio while the worker is still drawing its pixels.
            if self._sig is not None and self._active:
                self._sig.dimensions.emit(self._gen, page_w_pt, page_h_pt)

            # Exactly the scale the fast-path above asked for, so the result
            # lands on the cache entry it was compared against instead of a hair
            # off it, which would re-render forever.
            scale = self.target_scale(page_w_pt, page_h_pt)
            px_w, px_h = page_px_size(raw_w_pt, raw_h_pt, scale, self._rot)

            img = render_window(self._path, self._orig, px_w, px_h,
                                rotation=self._rot,
                                should_cancel=lambda: not self._active)
            if img is None and self._active:
                # Failed rather than cancelled: nothing else will ask for this
                # page. Try once at half the size, which is what a bitmap that
                # could not be allocated needs, and if that fails too show the
                # placeholder rather than leaving the page blank forever.
                logging.warning("render failed for %s page %s at scale %.3f; "
                                "retrying smaller", self._path, self._orig, scale)
                scale = _retry_scale(scale)
                px_w, px_h = page_px_size(raw_w_pt, raw_h_pt, scale, self._rot)
                img = render_window(self._path, self._orig, px_w, px_h,
                                    rotation=self._rot,
                                    should_cancel=lambda: not self._active)
                if img is None and self._active:
                    logging.error("render failed twice for %s page %s",
                                  self._path, self._orig)
                    self._emit(_render_image(self._path, self._orig,
                                             max(1, self._aw - 16), self._rot),
                               page_w_pt, page_h_pt, scale, [], False)
                    return
            if img is None or not self._active:
                return

            # Text boxes come from the shared cache, which walks the textpage
            # once per page and scales the result afterwards. Doing it here, per
            # render, was 62% of the cost of rendering a dense page — 215ms of
            # Python looping over 15,000 characters to recompute coordinates
            # that only needed multiplying.
            raw_chars, chars_complete = page_chars(
                self._path, self._orig, scale, self._rot, with_status=True)

            # A display render is the exact one for the current zoom, so it
            # takes the slot; a pre-render only fills an empty one. The fine
            # image is what is cached — that is the point of rendering finer
            # than the screen needs.
            # Reusing a bitmap also reuses its character boxes. Do not retain
            # incomplete boxes after a transient text extraction failure.
            if chars_complete:
                _FullPageCache.put(self._path, self._orig, self._rot,
                                   self._aw, self._ah,
                                   (img, page_w_pt, page_h_pt, scale, raw_chars),
                                   force=self._sig is not None, revision=revision)

            # The real thing, at the scale asked for: not provisional.
            self._emit(img, page_w_pt, page_h_pt, scale, raw_chars, False)
        except Exception:
            if self._sig is not None and self._active:
                img = _render_image(self._path, self._orig,
                                    max(1, self._aw - 16), self._rot)
                self._sig.ready.emit(self._gen, img, 0, 0, 0.0, 0.0, 1.0, [], False)


_prerender_enabled = True   # can be toggled via apply_performance_settings()


def prerender_enabled():
    """Whether speculative pre-rendering is on.

    A function, not the flag itself: apply_performance_settings rebinds
    _prerender_enabled, and a caller in another module that had imported the
    name would go on reading the value it was bound to at import time. That
    was one module when both lived together, and is two now.
    """
    return _prerender_enabled


def apply_performance_settings(prerender=True, thumb_bytes=None,
                               full_page_bytes=None):
    """Apply performance settings at runtime (called from PerformanceDialog).

    The two caches are bounded by memory, not by a number of entries: a
    rendered page is whatever its size and the window make it. Counting them
    is why the RAM setting looked inert — the full-page cache stopped at twelve
    entries from 40 % of RAM upwards, and each was assumed to be 70 MB when a
    real one is nearer 2.

    There is no thread count here. Rendering runs on one priority queue thread,
    and every pdfium call in the process is serialised by PDFIUM_LOCK anyway
    (tools/render/document_cache explains why), so more threads could not render
    anything faster.
    """
    global _prerender_enabled
    _prerender_enabled = bool(prerender)
    if thumb_bytes is not None:
        _ThumbnailCache.set_max_bytes(max(8 * 1024 * 1024, int(thumb_bytes)))
    if full_page_bytes is not None:
        _FullPageCache.set_max_bytes(max(16 * 1024 * 1024, int(full_page_bytes)))
