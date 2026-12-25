"""
Render.
"""
import os, time, tempfile
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from tools.render.caches import _ThumbnailCache
from tests.support import FX, _TMP, _app, _open_single_view, _settle, _spin


def test_dropping_queued_renders_cancels_tasks_and_preserves_priority():
    import threading
    from tools.render.queue import _RenderQueue

    started, release = threading.Event(), threading.Event()
    completed = []

    class Task:
        def __init__(self, label, block=False):
            self.label, self.block, self.active = label, block, True

        def cancel(self):
            self.active = False

        def run(self):
            if self.block:
                started.set()
                release.wait(5)
            else:
                completed.append(self.label)

    queue = _RenderQueue()
    try:
        queue.submit(Task("block", block=True), 0)
        assert started.wait(2)
        dropped = [Task("drop1"), Task("drop2")]
        for task, priority in ((Task("first"), 0), (Task("last"), 1),
                               (Task("second"), 0), (dropped[0], 2),
                               (dropped[1], 2), (Task("third"), 0)):
            queue.submit(task, priority)
        queue.cancel_queued(2)
        assert all(not task.active for task in dropped)
        release.set()
        deadline = time.monotonic() + 2
        while len(completed) < 4 and time.monotonic() < deadline:
            time.sleep(.01)
        assert completed == ["first", "second", "third", "last"]
    finally:
        release.set()
        queue.shutdown()


def test_dropped_render_cleanup_does_not_hold_the_queue_lock():
    import threading
    from tools.render.queue import _RenderQueue

    started, release = threading.Event(), threading.Event()
    queue = _RenderQueue()
    unlocked = []

    class Task:
        def __init__(self, block=False):
            self.block = block
            self.active = True

        def cancel(self):
            self.active = False

        def run(self):
            if self.block:
                started.set()
                release.wait(5)

        def _queue_discard(self):
            acquired = queue._lock.acquire(blocking=False)
            unlocked.append(acquired)
            if acquired:
                queue._lock.release()

    try:
        queue.submit(Task(block=True), 0)
        assert started.wait(2)
        cancelled = Task()
        queue.submit(cancelled, 2)
        queue.cancel_queued(2)
        assert not cancelled.active
        shutdown_task = Task()
        queue.submit(shutdown_task, 1)
        queue.shutdown(timeout=0)
        assert not shutdown_task.active
        rejected = Task()
        queue.submit(rejected, 1)
        assert not rejected.active
        assert unlocked == [True, True, True]
    finally:
        release.set()
        queue.shutdown()


def test_failed_render_task_is_cancelled_and_queue_continues():
    import threading
    from tools.render.queue import _RenderQueue

    finished = threading.Event()
    class Task:
        def __init__(self, fail):
            self.fail, self.active = fail, True
        def cancel(self):
            self.active = False
        def run(self):
            if self.fail:
                raise RuntimeError("render failed")
            finished.set()

    queue = _RenderQueue()
    failed = Task(True)
    try:
        queue.submit(failed, 0)
        queue.submit(Task(False), 1)
        assert finished.wait(2)
        assert not failed.active
    finally:
        queue.shutdown()


def test_grayscale_thumbnail_snapshot_leases_follow_queue_lifetime():
    import threading
    from unittest.mock import patch
    import tools.source_lifetime as base
    from tools.panels.grayscale import _LeasedThumbTask
    from tools.render.queue import _RenderQueue, _ThumbTask

    started, release = threading.Event(), threading.Event()
    rendered = []
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "view_test.pdf")
        with open(path, "wb") as stream:
            stream.write(b"snapshot")
        signature = ("test grayscale lease",)
        base._remember_snapshot(signature, path)
        queue = _RenderQueue()

        def render(task):
            started.set()
            if not release.wait(5):
                return
            with open(task._path, "rb") as stream:
                rendered.append(stream.read())

        try:
            with patch.object(_ThumbTask, "run", render):
                running = _LeasedThumbTask(0, 0, path, 0, 0, 128, None)
                queue.submit(running, 1)
                assert started.wait(2)
                dropped = _LeasedThumbTask(0, 1, path, 0, 0, 128, None)
                queue.submit(dropped, 1)
                base._forget_snapshot(signature)
                queue.cancel_queued(1)
                assert os.path.exists(path)
                assert base._SNAPSHOT_LEASES[path] == 1
                release.set()
                queue.shutdown()
                assert rendered == [b"snapshot"]
                assert not os.path.exists(path)
                assert path not in base._SNAPSHOT_LEASES
        finally:
            release.set()
            queue.shutdown()
            base._forget_snapshot(signature)


def test_stopped_render_queue_discards_new_thumbnail_lease():
    import tools.source_lifetime as base
    from tools.panels.grayscale import _LeasedThumbTask
    from tools.render.queue import _RenderQueue

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "view_test.pdf")
        with open(path, "wb") as stream:
            stream.write(b"snapshot")
        signature = ("test stopped queue lease",)
        base._remember_snapshot(signature, path)
        queue = _RenderQueue()
        queue.shutdown()
        task = _LeasedThumbTask(0, 0, path, 0, 0, 128, None)
        base._forget_snapshot(signature)
        queue.submit(task, 1)
        assert not os.path.exists(path)
        assert path not in base._SNAPSHOT_LEASES


def test_revision_cache_is_bounded_and_invalidation_forces_stat():
    from tools.render import caches

    original_stat = caches._stat_key
    original_limit = caches._REVISION_LIMIT
    calls = []
    try:
        caches._REVISION_CACHE.clear()
        caches._REVISION_LIMIT = 2
        caches._stat_key = lambda path: calls.append(path) or len(calls)
        assert caches._revision("a") == 1
        assert caches._revision("b") == 2
        assert caches._revision("a") == 1
        caches._revision("c")
        assert list(caches._REVISION_CACHE) == ["a", "c"]
        caches.invalidate_revision("a")
        assert caches._revision("a") == 4
    finally:
        caches._stat_key = original_stat
        caches._REVISION_LIMIT = original_limit
        caches._REVISION_CACHE.clear()


def _cache_fixture(tmp, name, n_pages, label):
    p = os.path.join(tmp, name)
    c = canvas.Canvas(p, pagesize=A4)
    for i in range(n_pages):
        c.setFont("Helvetica", 40); c.drawCentredString(300, 400, f"{label}{i}"); c.showPage()
    c.save()
    return p


def _count_parses():
    """Context-manager-ish spy returning (restore, parsed_paths)."""
    import pypdfium2 as _pdfium
    parsed = []
    real = _pdfium.PdfDocument
    class _Spy(real):
        def __init__(self, inp, *a, **k):
            if isinstance(inp, str): parsed.append(inp)
            super().__init__(inp, *a, **k)
    _pdfium.PdfDocument = _Spy
    def restore(): _pdfium.PdfDocument = real
    return restore, parsed


def test_page_geometry_reaches_the_viewer_before_raster_work():
    """A cold numbered sheet can take its real shape while pixels are pending."""
    from tools.render import queue

    path = _cache_fixture(_TMP, "early_dimensions.pdf", 1, "SHAPE")
    signals = queue._PageSignals()
    events = []
    signals.dimensions.connect(lambda _gen, w, h: events.append((w, h)))
    task = queue._PageRenderTask(42, path, 0, 0, 800, 600, 1.0, signals)
    original = queue.render_window
    def pending_pixels(*_args, **_kwargs):
        assert len(events) == 1 and all(abs(a - b) < 0.01 for a, b in zip(events[0], A4)), \
            "raster started before the page shape was sent"
        task.cancel()
        return None
    try:
        queue.render_window = pending_pixels
        task.run()
    finally:
        queue.render_window = original
    assert len(events) == 1


def test_page_geometry_does_not_load_complex_page_content():
    """Reading a cold sheet's shape must not wait for FPDF_LoadPage."""
    import pikepdf
    import pypdfium2 as pdfium
    from tools.render import region

    path = _cache_fixture(_TMP, "size_without_load.pdf", 1, "SIZE")
    with pikepdf.open(path, allow_overwriting_input=True) as doc:
        doc.pages[0].CropBox = [20, 40, 320, 500]
        doc.pages[0].Rotate = 90
        doc.save(path)
    original = region.open_page

    def forbid_page_load(*_args, **_kwargs):
        raise AssertionError("page content was loaded for a size read")

    region.open_page = forbid_page_load
    try:
        w, h = region.page_size_pt(path, 0)
    finally:
        region.open_page = original
    doc = pdfium.PdfDocument(path)
    try:
        page = doc[0]
        expected = (page.get_width(), page.get_height())
        page.close()
    finally:
        doc.close()
    assert abs(w - expected[0]) < 0.01 and abs(h - expected[1]) < 0.01


def test_character_cache_retries_failed_and_incomplete_reads():
    from contextlib import contextmanager
    from tools.render import region

    attempts = []

    class TextPage:
        def count_chars(self): return 2
        def get_text_range(self, index, length): return 'AB'[index]
        def get_charbox(self, index, loose=False):
            if len(attempts) == 2 and index == 1:
                raise ValueError('bad character')
            return (index, 0, index + 1, 1)
        def close(self): pass

    class Page:
        def get_height(self): return 10
        def get_textpage(self): return TextPage()

    @contextmanager
    def open_test_page(path, page):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError('temporary read failure')
        yield Page()

    original_open, original_revision = region.open_page, region._revision
    region.open_page = open_test_page
    region._revision = lambda path: ('character-retry-test',)
    try:
        assert region.page_chars('test', 0, 1) == []
        assert [row[0] for row in region.page_chars('test', 0, 1)] == ['A']
        assert [row[0] for row in region.page_chars('test', 0, 1)] == ['A', 'B']
        assert [row[0] for row in region.page_chars('test', 0, 2)] == ['A', 'B']
        assert len(attempts) == 3
    finally:
        region.open_page, region._revision = original_open, original_revision
        with region._metadata_lock:
            region._unit_chars.pop((('character-retry-test',), 0), None)


def test_full_render_does_not_cache_failed_text_extraction():
    from tools.render import queue, region

    path = _cache_fixture(_TMP, 'retry_render_text.pdf', 1, 'RETRY')
    original = region.open_page
    calls = []
    def fail_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError('temporary text failure')
        return original(*args, **kwargs)
    region.open_page = fail_once
    try:
        queue._FullPageCache.invalidate(path)
        queue._PageRenderTask(0, path, 0, 0, 500, 600, 1.0, None).run()
        assert queue._FullPageCache.get(path, 0, 0, 500, 600) is None
        queue._PageRenderTask(0, path, 0, 0, 500, 600, 1.0, None).run()
        cached = queue._FullPageCache.get(path, 0, 0, 500, 600)
        assert cached is not None and cached[4]
        assert len(calls) == 2
    finally:
        region.open_page = original
        queue._FullPageCache.invalidate(path)


def test_replaced_source_during_render_does_not_cache_old_pixels():
    from unittest.mock import patch
    from PyQt6.QtGui import QImage
    from tools.render import caches, queue

    image = QImage(20, 20, QImage.Format.Format_RGB32)
    image.fill(0)
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "document.pdf")
        replacement = os.path.join(root, "replacement.pdf")

        def reset_files():
            with open(path, "wb") as stream:
                stream.write(b"old")
            with open(replacement, "wb") as stream:
                stream.write(b"new document")
            caches.invalidate_revision(path)

        def render_then_replace(*_args, **_kwargs):
            os.replace(replacement, path)
            caches.invalidate_revision(path)
            return image

        try:
            reset_files()
            with patch.object(queue, "_render_image", side_effect=render_then_replace):
                queue._ThumbTask(0, 0, path, 0, 0, 128, None).run()
            assert caches._ThumbnailCache.get((path, 0, 0, 128)) is None

            reset_files()
            with patch.object(queue, "page_size_pt", return_value=(100, 100)), \
                 patch.object(queue, "render_window", side_effect=render_then_replace), \
                 patch.object(queue, "page_chars", return_value=([], True)):
                queue._PageRenderTask(0, path, 0, 0, 500, 600, 1.0, None).run()
            assert caches._FullPageCache.get(path, 0, 0, 500, 600) is None
        finally:
            caches._ThumbnailCache.invalidate(path)
            caches._FullPageCache.invalidate(path)
            caches.invalidate_revision(path)


def test_failed_thumbnail_is_shown_but_not_cached_and_can_be_retried():
    from unittest.mock import patch
    from types import SimpleNamespace
    from tools.render import images, queue

    path = FX["normal"]
    key = (path, 0, 0, 128)
    rendered = []
    signals = SimpleNamespace(ready=SimpleNamespace(
        emit=lambda *args: rendered.append(args[-1])))
    original = images.render_window
    _ThumbnailCache.invalidate(path)
    try:
        with patch.object(images, "render_window", side_effect=[None, original(path, 0, 128, 180)]):
            queue._ThumbTask(0, 0, path, 0, 0, 128, signals).run()
            assert len(rendered) == 1 and not rendered[0].isNull()
            assert _ThumbnailCache.get(key) is None
            queue._ThumbTask(0, 0, path, 0, 0, 128, signals).run()
            assert len(rendered) == 2
            assert _ThumbnailCache.get(key) is not None
    finally:
        _ThumbnailCache.invalidate(path)


def test_stale_render_cannot_replace_a_newer_cached_image():
    from PyQt6.QtGui import QImage
    from tools.render import caches
    from tools.render.document_cache import _stat_key

    old_image = QImage(10, 10, QImage.Format.Format_RGB32)
    new_image = QImage(20, 20, QImage.Format.Format_RGB32)
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "document.pdf")
        replacement = os.path.join(root, "replacement.pdf")
        with open(path, "wb") as stream:
            stream.write(b"old")
        old_revision = _stat_key(path)
        with open(replacement, "wb") as stream:
            stream.write(b"new")
        os.replace(replacement, path)
        caches.invalidate_revision(path)
        key = (path, 0, 0, 128)
        try:
            caches._ThumbnailCache.put(key, new_image)
            caches._ThumbnailCache.put(key, old_image, revision=old_revision)
            assert caches._ThumbnailCache.get(key).width() == 20
            caches._FullPageCache.put(path, 0, 0, 500, 600, (new_image, 1, 1, 1, []))
            caches._FullPageCache.put(path, 0, 0, 500, 600, (old_image, 1, 1, 1, []),
                                     force=True, revision=old_revision)
            assert caches._FullPageCache.get(path, 0, 0, 500, 600)[0].width() == 20
        finally:
            caches._ThumbnailCache.invalidate(path)
            caches._FullPageCache.invalidate(path)
            caches.invalidate_revision(path)


def test_render_does_not_promote_a_thumbnail_from_an_old_stat_cache():
    from unittest.mock import patch
    from PyQt6.QtGui import QImage
    from tools.render import caches, queue

    old_image = QImage(256, 256, QImage.Format.Format_RGB32)
    new_image = QImage(128, 128, QImage.Format.Format_RGB32)
    with tempfile.TemporaryDirectory() as root:
        path = os.path.join(root, "document.pdf")
        replacement = os.path.join(root, "replacement.pdf")
        with open(path, "wb") as stream:
            stream.write(b"old")
        try:
            caches._ThumbnailCache.put((path, 0, 0, 256), old_image)
            with open(replacement, "wb") as stream:
                stream.write(b"new")
            os.replace(replacement, path)
            # Keep the old stat entry live deterministically instead of relying
            # on how fast the filesystem and test machine happen to be.
            with patch.object(caches, "_REVISION_TTL", 60):
                with patch.object(queue, "_render_image", return_value=new_image) as render:
                    queue._ThumbTask(0, 0, path, 0, 0, 128, None).run()
                assert render.call_count == 1
                caches.invalidate_revision(path)
                assert caches._ThumbnailCache.get((path, 0, 0, 128)) is new_image
        finally:
            caches._ThumbnailCache.invalidate(path)
            caches.invalidate_revision(path)
def test_background_work_uses_one_mechanism():
    """Structural guard. There were three ways to run work off the GUI thread:
    QThread subclasses, bare threading.Thread(daemon=True), and _RenderQueue.
    The bare threads were owned by nobody and could not be cancelled or waited
    for. Everything fire-and-forget now goes through tools/jobs.py; _RenderQueue
    keeps its own loop for reasons written at its definition."""
    import ast, pathlib
    # _RenderQueue's own worker is the documented exception, identified by the
    # class it lives in. This used to be a line-number range, which every edit
    # above it silently moved out from under.
    ALLOWED_IN = {"_RenderQueue"}
    # tools/jobs.py is the mechanism, not a way around it: Progress.run_many
    # fans a batch of subprocesses out over one thread each, and those threads
    # have every property this guard exists to require — owned (joined before
    # run_many returns), cancellable (each polls the job's flag between waits),
    # and waited for. A thread here is the one mechanism doing its job.
    ALLOWED_FILES = {"jobs.py"}
    offenders = []
    for f in sorted(pathlib.Path(".").glob("tools/**/*.py")):
        if f.name in ALLOWED_FILES:
            continue
        tree = ast.parse(f.read_text())
        enclosing = {}
        for cls in [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)]:
            for n in ast.walk(cls):
                enclosing.setdefault(n, cls.name)
        for n in ast.walk(tree):
            if isinstance(n, ast.ClassDef):
                bases = [getattr(b, "id", getattr(b, "attr", "")) for b in n.bases]
                if any(b == "QThread" for b in bases):
                    offenders.append(f"{f}:{n.lineno} class {n.name}(QThread)")
            if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "Thread":
                if enclosing.get(n) not in ALLOWED_IN:
                    offenders.append(f"{f}:{n.lineno} threading.Thread(...)")
    assert not offenders, "background work outside tools/jobs.py:\n  " + "\n  ".join(offenders)


def test_a_job_outlives_the_reference_that_started_it():
    """No worker may depend on a local staying in scope. Dropping every caller
    reference to a running job must not free it — that is the crash class:
    a QThread destroyed inside run() aborts the process."""
    import gc, threading as _th
    from tools import jobs
    entered, release, finished = _th.Event(), _th.Event(), []
    def work(job):
        entered.set()
        release.wait(5)
        return "survived"
    jobs.submit(work, name="orphan", on_done=finished.append)   # return value dropped
    assert entered.wait(5), "the job never started"
    gc.collect(); gc.collect()          # nothing local refers to it now
    release.set()
    assert _settle(None, lambda: finished == ["survived"], tries=300), \
        f"the orphaned job did not deliver its result ({finished})"
    assert jobs.cancel_all(2000) >= 0


def test_jobs_are_cancelled_on_tab_close_and_on_shutdown():
    """Every worker needs a cancellation path, reachable from tab close and from
    app shutdown. A print job outliving its dialog used to emit into a widget
    that was being deleted."""
    import time as _t
    from tools import jobs
    import tools.render.queue as pv
    from tools.viewer.panel import PageViewerPanel

    def polling(sink):
        """Work that notices cancellation, like the real job bodies do."""
        def work(job):
            for _ in range(600):
                if job.cancelled:
                    break
                _t.sleep(0.005)
            sink.append(job.cancelled)
        return work

    jobs.cancel_all(2000)
    vp = PageViewerPanel(); vp.resize(600, 400); vp.show()
    vp.open_file(FX["normal"]); _spin(40, 0.01)
    tab = vp.tabs.currentWidget()

    seen = []
    jobs.submit(polling(seen), owner=tab, name="tab-work")
    _spin(10, 0.01)
    vp._close_tab(vp.tabs.indexOf(tab))          # closing the tab cancels it
    assert _settle(vp, lambda: seen, tries=400), "the job never stopped"
    assert seen == [True], f"tab close did not cancel its work ({seen})"

    # …and the shutdown path cancels whatever is left. The render queue's own
    # shutdown is stubbed out here: it is a one-way switch, and killing it would
    # leave every later test with no renderer.
    seen2 = []
    jobs.submit(polling(seen2), owner=None, name="stray")
    _spin(10, 0.01)
    real_stop = pv._render_queue.shutdown
    pv._render_queue.shutdown = lambda *a, **k: None
    try:
        pv.shutdown_render_queue(2.0)
    finally:
        pv._render_queue.shutdown = real_stop
    assert seen2 == [True], f"shutdown did not cancel outstanding work ({seen2})"
    assert not jobs.active_jobs(), "jobs still running after shutdown"
    vp.deleteLater()


def test_document_cache_reuses_and_reloads():
    """The point of the cache: parse a file once, not once per page. And a file
    that changed on disk must not come back from it — the page manager rewrites
    its temp PDFs constantly, sometimes within the same millisecond."""
    from tools.render import document_cache as dc
    tmp = tempfile.mkdtemp(dir=_TMP)
    dc.close_all()
    a = _cache_fixture(tmp, "a.pdf", 2, "A")

    restore, parsed = _count_parses()
    try:
        for _ in range(6):
            with dc.page_document(a) as doc:
                assert len(doc) == 2
        assert parsed.count(a) == 1, f"parsed {parsed.count(a)}x for 6 opens"

        time.sleep(0.01)
        _cache_fixture(tmp, "a.pdf", 3, "B")      # same path, new revision
        with dc.page_document(a) as doc:
            assert len(doc) == 3, "an edited file came back from the cache"
        assert parsed.count(a) == 2, "the new revision was not parsed"
        assert dc.stats()["open"] == 1, "the superseded revision was left open"

        for i in range(dc.MAX_DOCUMENTS + 4):     # push past the cap
            with dc.page_document(_cache_fixture(tmp, f"x{i}.pdf", 1, "X")):
                pass
        assert dc.stats()["open"] <= dc.MAX_DOCUMENTS, dc.stats()
    finally:
        restore()
        dc.close_all()
    assert dc.stats()["open"] == 0, "close_all left documents open"


def test_same_size_and_timestamp_replacement_invalidates_document_and_thumbnail():
    from unittest.mock import patch
    from PyQt6.QtGui import QImage
    from pypdf import PdfWriter
    from tools.render import caches, document_cache as dc
    from tools.render.region import page_size_pt

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        path = os.path.join(folder, "source.pdf")
        replacement = os.path.join(folder, "replacement.pdf")
        for target, width in ((path, 100), (replacement, 200)):
            writer = PdfWriter()
            writer.add_blank_page(width=width, height=300)
            writer.write(target)
        original = os.stat(path)
        assert os.stat(replacement).st_size == original.st_size
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        key = (path, 0, 0, 128)
        dc.close_all()
        caches._ThumbnailCache.invalidate(path)
        caches.invalidate_revision(path)
        try:
            with patch.object(caches, "_REVISION_TTL", 0):
                assert page_size_pt(path, 0)[0] == 100
                image = QImage(1, 1, QImage.Format.Format_RGB32)
                caches._ThumbnailCache.put(key, image)
                assert caches._ThumbnailCache.get(key) is not None
                os.replace(replacement, path)
                assert os.stat(path).st_mtime_ns == original.st_mtime_ns
                assert caches._ThumbnailCache.get(key) is None
                assert page_size_pt(path, 0)[0] == 200
        finally:
            caches._ThumbnailCache.invalidate(path)
            caches.invalidate_revision(path)
            dc.release(path)


def test_document_cache_retries_when_file_changes_during_open():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.render import document_cache as dc

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        path = os.path.join(folder, "source.pdf")
        replacement = os.path.join(folder, "replacement.pdf")
        for target, width in ((path, 100), (replacement, 200)):
            writer = PdfWriter()
            writer.add_blank_page(width=width, height=300)
            writer.write(target)
        dc.close_all()
        opened = []
        original_open = dc.open_document

        def replace_during_open(name):
            doc = original_open(name)
            opened.append(doc)
            if len(opened) == 1:
                os.replace(replacement, path)
            return doc

        try:
            with patch.object(dc, "open_document", side_effect=replace_during_open):
                with dc.open_page(path, 0) as page:
                    assert page.get_width() == 200
            assert len(opened) == 2
            assert not opened[0].raw
            assert dc.stats()["open"] == 1
        finally:
            dc.close_all()


def test_document_cache_bounds_retries_for_a_continuously_changing_file():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.render import document_cache as dc

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        path = os.path.join(folder, "changing.pdf")
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=300)
        writer.write(path)
        dc.close_all()
        opened = []
        original_open = dc.open_document

        def change_during_open(name):
            doc = original_open(name)
            opened.append(doc)
            info = os.stat(name)
            os.utime(name, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            return doc

        try:
            with patch.object(dc, "open_document", side_effect=change_during_open):
                try:
                    dc._checkout(path)
                except RuntimeError as exc:
                    assert "changed repeatedly" in str(exc)
                else:
                    raise AssertionError("a continuously changing file was cached")
            assert len(opened) == 3 and all(not doc.raw for doc in opened)
            assert dc.stats()["open"] == 0
        finally:
            dc.close_all()


def test_document_cache_never_closes_a_document_in_use():
    """Eviction drops a handle from the registry at once but must leave the
    close to its last user. Closing a document mid-render is a use-after-free in
    pdfium, i.e. a crash with no Python traceback to find it by."""
    from tools.render import document_cache as dc
    tmp = tempfile.mkdtemp(dir=_TMP)
    dc.close_all()
    keep = _cache_fixture(tmp, "keep.pdf", 1, "K")

    handle = dc._checkout(keep)          # stand in for being inside page_document
    try:
        for i in range(dc.MAX_DOCUMENTS + 3):
            with dc.page_document(_cache_fixture(tmp, f"e{i}.pdf", 1, "E")):
                pass
        assert handle.retired, "the handle should have been evicted by now"
        assert handle.users == 1, f"users={handle.users}"
        with handle.lock:                # still usable while checked out
            page = handle.doc[0]
            try:
                assert page.get_width() > 0
            finally:
                page.close()
    finally:
        dc._checkin(handle)

    try:
        handle.doc[0]
        still_open = True
    except Exception:
        still_open = False
    assert not still_open, "an evicted document was left open after its last user"
    dc.close_all()


def test_retired_page_finalizers_run_under_pdfium_lock_after_last_user():
    from tools.render import document_cache as dc

    events = []

    class Document:
        def close(self):
            events.append(("document", dc.PDFIUM_LOCK._is_owned(),
                           dc._registry_lock.locked(), dc._pages_lock.locked()))

    class Page:
        def __del__(self):
            events.append(("page", dc.PDFIUM_LOCK._is_owned(),
                           dc._registry_lock.locked(), dc._pages_lock.locked()))

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        path = os.path.join(folder, "source.pdf")
        with open(path, "wb") as stream:
            stream.write(b"identity")
        dc.close_all()
        key = dc._stat_key(path)
        handle = dc.DocumentHandle(path, key, Document())
        handle.users = 1
        with dc._registry_lock:
            dc._registry[key] = handle
        with dc._pages_lock:
            dc._pages[handle, 0] = Page()
        try:
            assert dc.release(path) == 1
            assert not events, "a page was finalized while its handle was in use"
            dc._checkin(handle)
            assert events == [("document", True, False, False),
                              ("page", True, False, False)]
        finally:
            dc.close_all()


def test_retired_document_closes_real_cached_pdfium_pages():
    from tools.render import document_cache as dc

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        path = _cache_fixture(folder, "retired.pdf", 1, "A")
        dc.close_all()
        try:
            with dc.open_page(path, 0) as page:
                assert page.raw
            assert page.raw
            assert dc.release(path) == 1
            assert not page.raw
        finally:
            dc.close_all()


def test_reopened_document_does_not_share_pages_with_retired_handle():
    from unittest.mock import patch
    from tools.render import document_cache as dc

    dc.close_all()
    with tempfile.TemporaryDirectory(dir=_TMP) as tmp:
        path = _cache_fixture(tmp, 'reopened.pdf', 1, 'A')
        old = dc._checkout(path)
        try:
            dc.release(path)
            with dc.open_page(path, 0) as new_page:
                new_doc = new_page.pdf
            # This checkout started before release but reached the page cache
            # after a new document for the same file was opened.
            reserved, old = old, None  # open_page takes over the checkout
            with patch.object(dc, '_checkout', return_value=reserved):
                with dc.open_page(path, 0) as old_page:
                    assert old_page.pdf is reserved.doc
                    assert old_page.pdf is not new_doc
            with dc.open_page(path, 0) as page:
                assert page.pdf is new_doc and page.raw
            assert dc.stats()['pages'] == 1
        finally:
            if old is not None:
                dc._checkin(old)
            dc.close_all()


def test_a_narrower_thumbnail_is_shrunk_not_re_rendered():
    """Rendering a thumbnail costs what walking the page's drawing costs, near
    enough whatever size comes out — a 160x113 thumbnail of a page carrying
    580,000 stroked segments measured 1221 ms against 1307 ms for the whole
    sheet. Thumbnail widths are derived from the window's, so dragging it used
    to re-render every card at every width it passed through."""
    # The module _ThumbTask resolves _render_image in, which is where the spy
    # has to go — patching a re-export elsewhere would rebind a name nothing
    # looks up.
    import tools.render.queue as pv
    from tools.render.queue import _ThumbTask, _thumb_render_width
    from tools.render.caches import _ThumbnailCache
    _ThumbnailCache.invalidate()
    rendered = []
    original = pv._render_image

    def spy(*a, **k):
        rendered.append(a[2])          # the width asked of pdfium
        return original(*a, **k)

    pv._render_image = spy
    try:
        wide = _thumb_render_width(600)
        _ThumbTask(0, 0, FX["normal"], 0, 0, wide, None).run()
        assert rendered == [wide], rendered

        # Anything at or below that width comes from the wide one.
        for want in (wide, wide - 1, wide // 2, 64):
            _ThumbTask(0, 0, FX["normal"], 0, 0, want, None).run()
            img = _ThumbnailCache.get((FX["normal"], 0, 0, want))
            assert img is not None and img.width() == want, \
                f"width {want}: got {img and img.width()}"
        assert rendered == [wide], \
            f"a narrower thumbnail was rendered again, not shrunk: {rendered}"

        # A wider one is a real render: stretching the cached image would show.
        _ThumbTask(0, 0, FX["normal"], 0, 0, wide * 2, None).run()
        assert rendered == [wide, wide * 2], \
            f"a wider thumbnail was stretched from a smaller render: {rendered}"

        # And the widths asked for land on a ladder, or none of the above ever
        # gets a hit: the window changes them a pixel at a time.
        assert len({_thumb_render_width(w) for w in range(300, 380)}) == 1, \
            "thumbnail widths are not quantised"
        assert _thumb_render_width(300) >= 300, "a thumbnail would be stretched"
    finally:
        pv._render_image = original
        _ThumbnailCache.invalidate()


def test_rotated_thumbnail_reuse_keeps_the_requested_display_size():
    import tools.render.queue as queue
    from tools.render.region import page_size_pt

    path = FX["normal"]
    _ThumbnailCache.invalidate(path)
    original = queue._render_image
    renders = []

    def render(*args, **kwargs):
        renders.append(args[2])
        return original(*args, **kwargs)

    queue._render_image = render
    try:
        pw, ph = page_size_pt(path, 0)
        for width in (256, 200):
            queue._ThumbTask(0, 0, path, 0, 90, width, None).run()
            image = _ThumbnailCache.get((path, 0, 90, width))
            assert image.height() == width
            assert image.width() == round(width * ph / pw)
        assert renders == [256]
    finally:
        queue._render_image = original
        _ThumbnailCache.invalidate(path)


def _count_page_loads():
    """Spy on FPDF_LoadPage. Returns (restore, loaded) where `loaded` collects
    the page indexes asked for."""
    import pypdfium2 as _pdfium
    loaded = []
    real = _pdfium.PdfDocument.__getitem__

    def spy(self, i):
        loaded.append(i)
        return real(self, i)

    _pdfium.PdfDocument.__getitem__ = spy

    def restore():
        _pdfium.PdfDocument.__getitem__ = real
    return restore, loaded


def _heavy_page_pdf():
    """One page with enough vector work on it that rendering takes long enough
    to be interrupted — a few thousand strokes, which is an ordinary map or
    layout plan and nothing exotic."""
    p = os.path.join(_TMP, "heavy_render.pdf")
    if not os.path.exists(p):
        c = canvas.Canvas(p, pagesize=A4)
        c.setLineWidth(0.2)
        for i in range(6000):
            c.setStrokeColorRGB((i % 7) / 7, (i % 5) / 5, (i % 3) / 3)
            c.line((i * 7) % 595, (i * 13) % 842, (i * 29) % 595, (i * 37) % 842)
        c.showPage(); c.save()
    return p


def test_a_page_is_loaded_once_not_once_per_render():
    """Caching the document only moved the cost down a level: every render still
    called FPDF_LoadPage and threw the parse away afterwards. On a poster-sized
    page that was 351 ms — 1444 ms for the worst page of the file measured —
    paid again on every pan, every zoom step and every page turn back."""
    from tools.render import document_cache as dc
    from tools.render.region import render_region
    dc.close_all()
    restore, loaded = _count_page_loads()
    try:
        for i in range(5):
            img = render_region(FX["framed"], 0, 2.0, i * 20, 0, 200, 150)
            assert img is not None and img.width() == 200
        assert loaded.count(0) == 1, \
            f"page 0 was loaded {loaded.count(0)}x for 5 window renders"

        # …and the cache is bounded, or a long document would hold every page
        # it ever showed. A loaded page is not small.
        del loaded[:]
        for i in range(dc.MAX_PAGES + 3):
            render_region(_cache_fixture(_TMP, "many.pdf", dc.MAX_PAGES + 3, "M"),
                          i, 1.0, 0, 0, 60, 60)
        assert dc.stats()["pages"] <= dc.MAX_PAGES, dc.stats()
    finally:
        restore()
        dc.close_all()
    assert dc.stats()["pages"] == 0, "close_all left pages loaded"


def test_a_closed_cached_page_is_reloaded_before_rendering():
    """A closed native page handle must not become a permanent blank page.

    The live four-page A0 case left a PdfPage wrapper in the cache after its
    native handle was closed. Every attempted render then passed None to
    FPDF_RenderPageBitmap_Start and the numbered stand-in never went away.
    """
    from tools.render import document_cache as dc
    from tools.render.raster import render_window

    dc.close_all()
    try:
        with dc.open_page(FX["normal"], 3) as page:
            page.close()   # reproduce the stale wrapper observed in the cache
        image = render_window(FX["normal"], 3, 240, 320)
        assert image is not None and image.width() == 240
        with dc.open_page(FX["normal"], 3) as page:
            assert page.raw, "the cache kept the closed native page handle"
    finally:
        dc.close_all()


def test_a_render_in_flight_can_be_abandoned():
    """A render used to be one uninterruptible call into pdfium: 130-550 ms on a
    complex page, during which the render thread held the process-wide pdfium
    lock. Turning the page meant waiting for a pre-render nobody wanted to
    finish first. pdfium's progressive API renders in slices instead, and the
    cancel is checked between them."""
    from tools.render.raster import render_window
    from tools.render.region import page_px_size, page_size_pt
    src = _heavy_page_pdf()
    w_pt, h_pt = page_size_pt(src, 0)
    px = page_px_size(w_pt, h_pt, 2.0)

    checks = [0]
    t0 = time.perf_counter()
    whole = render_window(src, 0, *px, should_cancel=lambda: checks.__setitem__(0, checks[0] + 1))
    full_ms = (time.perf_counter() - t0) * 1000
    assert whole is not None and (whole.width(), whole.height()) == px
    assert checks[0] > 3, \
        f"the render was one uninterruptible call (cancel asked {checks[0]}x)"

    stop = [0]
    def cancel_second_time():
        stop[0] += 1
        return stop[0] >= 2

    t0 = time.perf_counter()
    out = render_window(src, 0, *px, should_cancel=cancel_second_time)
    stop_ms = (time.perf_counter() - t0) * 1000
    assert out is None, "a cancelled render still produced an image"
    assert stop_ms < full_ms / 2, \
        f"cancelling took {stop_ms:.0f} ms of the {full_ms:.0f} ms render"
    return f"{full_ms:.0f} ms render, cancelled in {stop_ms:.0f} ms"


def test_closing_a_tab_releases_the_parsed_document():
    """A loaded page of a big PDF is hundreds of megabytes. Keeping the document
    and its pages parsed for a tab the user has closed is the largest single
    thing this app can hold on to for no reason."""
    from tools.viewer.panel import PageViewerPanel
    from tools.render import document_cache as dc
    dc.close_all()
    vp = PageViewerPanel(); vp.resize(900, 700); vp.show()
    try:
        vp.open_file(FX["normal"])
        _settle(vp, lambda: vp.tabs.count() and dc.stats()["open"], tries=200)
        assert dc.stats()["open"] >= 1, "the file was never parsed"
        vp._close_tab(vp.tabs.indexOf(vp.tabs.currentWidget()))
        _app.processEvents()
        paths = dc.stats()["paths"]
        assert not any(os.path.samefile(p, FX["normal"])
                       for p in paths if os.path.exists(p)), \
            f"the closed document is still cached: {paths}"
    finally:
        vp.deleteLater(); _app.processEvents()
        dc.close_all()


def test_hidden_view_does_not_schedule_speculative_renders():
    from unittest.mock import patch
    from tools.render.queue import _render_queue

    vp, sv = _open_single_view(FX["booklet32"])
    try:
        vp.hide()
        assert not sv.isVisible()
        sv._prerender_aim = 0
        with patch.object(_render_queue, "submit") as submit:
            sv._prerender_all()
        assert not submit.called
        assert sv._prerender_aim is None
    finally:
        vp.deleteLater(); _app.processEvents()


def test_the_prerender_window_follows_the_reader():
    """Pre-rendering ran once, 400 ms after the file opened, over a window around
    page 1 — so it warmed pages the user had already seen and never the ones
    ahead of them. Ten pages in, every turn was a cold render again."""
    from tools.render.caches import _FullPageCache
    vp, sv = _open_single_view(FX["booklet32"])
    try:
        _settle(vp, lambda: sv._prerender_tasks, tries=200)
        sv.go_to(20)
        assert _settle(vp, lambda: any(
            _FullPageCache.get(sv.pdf_path, i, 0,
                               sv._view.width(), sv._view.height()) is not None
            for i in (21, 22)), tries=400), \
            "nothing ahead of page 20 was pre-rendered"
    finally:
        vp.deleteLater(); _app.processEvents()


def test_render_paths_go_through_the_document_cache():
    """_render_image used to open and close the whole PDF for every single page.
    Five pages of one file should now cost one parse."""
    from tools.render.images import _render_image
    from tools.render import document_cache as dc
    dc.close_all()
    restore, parsed = _count_parses()
    try:
        for i in range(5):
            img = _render_image(FX["normal"], i, 90)
            assert not img.isNull() and img.width() == 90
            # not the "could not render" fill
            assert (img.pixel(img.width() // 2, img.height() // 2) & 0xFFFFFF) != 0x2A3A5A
        n = parsed.count(FX["normal"])
        assert n == 1, f"the file was parsed {n}x for 5 page renders"
    finally:
        restore()
        dc.close_all()


def test_page_cache_budget_includes_character_geometry():
    from PyQt6.QtGui import QImage
    from tools.render.caches import _FullPageCache

    previous = _FullPageCache.MAX_BYTES
    try:
        _FullPageCache.invalidate()
        image = QImage(10, 10, QImage.Format.Format_RGB32)
        chars = [("a", float(i), 0.0, 1.0, 2.0) for i in range(1000)]
        _FullPageCache.set_max_bytes(100_000)
        for page in range(2):
            _FullPageCache.put("/nonexistent/text.pdf", page, 0, 800, 600,
                               (image, 595.0, 842.0, 1.0, chars), force=True)
        # One oversized visible entry is deliberately retained; two must not
        # fit merely because their raster images are tiny.
        assert len(_FullPageCache._store) == 1
        assert _FullPageCache._bytes > image.sizeInBytes()
    finally:
        _FullPageCache.invalidate()
        _FullPageCache.set_max_bytes(previous)


def test_unit_character_cache_evicts_by_bytes_and_skips_oversized_pages():
    from unittest.mock import patch
    from tools.render import region
    from tools.render.caches import _character_bytes

    chars = [("a", float(i), 0.0, 1.0, 2.0) for i in range(100)]
    budget = _character_bytes(chars) + 1
    with region._metadata_lock:
        region._unit_chars.clear()
    try:
        with patch.object(region, "_UNIT_CHARS_BYTES_MAX", budget):
            region._remember_unit_chars(("first", 0), chars)
            region._remember_unit_chars(("second", 0), chars)
            assert list(region._unit_chars) == [("second", 0)]
            region._remember_unit_chars(("oversized", 0), chars * 2)
            assert list(region._unit_chars) == [("second", 0)]
    finally:
        with region._metadata_lock:
            region._unit_chars.clear()


def test_the_page_cache_is_bounded_by_memory_not_by_a_page_count():
    """How many pages stay rendered depends on how big they are.

    Both caches counted entries. The full-page one stopped at twelve from 40 %
    of RAM upwards — so the slider did nothing above that — and each entry was
    assumed to be 70 MB when a page rendered to a normal window is nearer 2.
    A count of entries says nothing about the memory in use, which is what the
    setting is choosing.
    """
    from PyQt6.QtGui import QImage
    from tools.render.caches import _FullPageCache

    before = _FullPageCache.MAX_BYTES
    try:
        _FullPageCache.invalidate()
        # Ten identical renders, budget for about four of them.
        img = QImage(500, 500, QImage.Format.Format_RGB32)
        one = int(img.sizeInBytes())
        _FullPageCache.MAX_BYTES = one * 4 + one // 2
        for i in range(10):
            _FullPageCache.put(f"/nonexistent/doc.pdf", i, 0, 800, 600,
                               (img, 595.0, 842.0, 1.0, []), force=True)
        held = len(_FullPageCache._store)
        assert _FullPageCache._bytes <= _FullPageCache.MAX_BYTES, \
            f"{_FullPageCache._bytes} bytes held against a budget of " \
            f"{_FullPageCache.MAX_BYTES}"
        assert 3 <= held <= 5, f"expected about four pages to fit, held {held}"

        # Twice the budget, twice the pages — the thing the old count could not
        # express once it hit its ceiling.
        _FullPageCache.MAX_BYTES = one * 8 + one // 2
        for i in range(10, 20):
            _FullPageCache.put("/nonexistent/doc.pdf", i, 0, 800, 600,
                               (img, 595.0, 842.0, 1.0, []), force=True)
        assert 7 <= len(_FullPageCache._store) <= 9, \
            f"doubling the budget held {len(_FullPageCache._store)}, not ~8"

        # And a bigger page means fewer of them fit, without anyone saying so.
        small_capacity = _FullPageCache.capacity()
        _FullPageCache.invalidate()
        big = QImage(1500, 1500, QImage.Format.Format_RGB32)
        _FullPageCache.put("/nonexistent/big.pdf", 0, 0, 800, 600,
                           (big, 595.0, 842.0, 1.0, []), force=True)
        assert _FullPageCache.capacity() < small_capacity, (
            f"a page {int(big.sizeInBytes()) // one}x the size still reports "
            f"room for {_FullPageCache.capacity()} of them")
    finally:
        _FullPageCache.MAX_BYTES = before
        _FullPageCache.invalidate()
    return "budget honoured, capacity follows page size"


def test_switching_tabs_does_not_throw_away_the_other_tab_s_renders():
    """Going back to a file you had open should not start rendering from
    scratch.

    Every tab change evicted the full-page renders of every other tab, keeping
    only the page each was showing, on the reasoning that it "can re-render
    quickly when the user switches back". That is true of a page of text and
    false of the ones this application exists for — seconds each, and a whole
    document of them.

    It was written when the cache held six entries and evicting another tab was
    the only way to make room. The cache is bounded by memory now, and
    _priority_evict already drops other tabs first when room is actually
    needed."""
    from tools.viewer.panel import PageViewerPanel
    from tools.render.caches import _FullPageCache
    from tests.support import _settle, _spin
    from tools.app_state import AppState

    _FullPageCache.invalidate()
    vp = PageViewerPanel(); vp.resize(900, 700); vp.show()
    state = AppState.get()
    signalled = []

    def capture_context(path):
        signalled.append((path, state.page_model))

    state.pdf_changed.connect(capture_context)
    try:
        vp.open_file(FX["normal"])
        _settle(vp, lambda: vp.tabs.count() and vp.tabs.currentWidget().single._last_pm,
                tries=300)
        sv = vp.tabs.currentWidget().single
        for i in range(4):
            sv.go_to(i + 1)
            _settle(vp, lambda: sv._render_task is None and sv._region_task is None,
                    tries=200)
        first = {k[1] for k in _FullPageCache._store if k[0] == FX["normal"]}
        assert len(first) >= 3, f"the fixture only cached {sorted(first)}"

        vp.open_file(FX["color"])
        _spin(40)
        for idx in (0, 1, 0):                 # back and forth, as a reader does
            vp.tabs.setCurrentIndex(idx)
            tab = vp.tabs.currentWidget()
            assert signalled[-1] == (tab.pdf_path, tab.model)
            _spin(20)

        kept = {k[1] for k in _FullPageCache._store if k[0] == FX["normal"]}
        assert kept >= first, (
            f"switching tabs discarded pages {sorted(first - kept)} of the file "
            f"that was left — it will render them all again")
    finally:
        state.pdf_changed.disconnect(capture_context)
        vp.deleteLater(); _app.processEvents()
    return f"{len(first)} rendered pages survived three tab switches"


def _filled_form_pdf(name="filled_form.pdf"):
    """A form with a value in it and NeedAppearances set — how nearly every
    tool that fills a form leaves it, saying "viewer, draw this"."""
    from reportlab.pdfgen import canvas
    from reportlab.lib.pagesizes import A4
    from pypdf import PdfWriter
    blank = os.path.join(_TMP, "blank_" + name)
    c = canvas.Canvas(blank, pagesize=A4)
    c.setFont("Helvetica", 12); c.drawString(60, 780, "Auftrag")
    c.acroForm.textfield(name="kunde", x=60, y=700, width=300, height=24,
                         borderWidth=1, fontSize=12)
    c.showPage(); c.save()

    out = os.path.join(_TMP, name)
    w = PdfWriter(clone_from=blank)
    w.update_page_form_field_values(w.pages[0], {"kunde": "Firma Muster GmbH"},
                                    auto_regenerate=True)
    with open(out, "wb") as f:
        w.write(f)
    return out


def _field_dark(path, scale=2):
    """Dark pixels inside the reportlab text field at `scale`.

    The field is at (60, 700) pt, 300×24, on A4. Image y is from the top.
    """
    from PIL import Image
    from tools.render.raster import render_window
    from tools.render.region import page_px_size, page_size_pt
    from tools.render import document_cache as dc
    w_pt, h_pt = page_size_pt(path, 0)
    px = page_px_size(w_pt, h_pt, scale)
    img = render_window(path, 0, *px)
    assert img is not None, "render_window returned nothing"
    png = os.path.join(_TMP, "field_dark.png")
    img.save(png)
    pil = Image.open(png).convert("L")
    # (x, y from bottom, w, h) → image crop at `scale`
    x0, y0, fw, fh = 60 * scale, (842 - 700 - 24) * scale, 300 * scale, 24 * scale
    crop = pil.crop((int(x0), int(y0), int(x0 + fw), int(y0 + fh)))
    dc.close_all()
    return sum(1 for v in crop.get_flattened_data() if v < 200)


def test_a_filled_in_form_is_not_rendered_empty():
    """A field's typed value is painted by pdfium's form-fill pass
    (FPDF_FFLDraw), not by FPDF_ANNOT. The viewer rasterises through the
    progressive API and used to skip that pass, so a delivery note the
    customer filled in showed blank here — thumbnails, page view, print
    preview — while Acrobat showed it filled.

    Checked through render_window, which is what the viewer actually calls.
    page.render() already drew forms; testing that hid the bug.
    """
    from tools.render import document_cache as dc
    src = _filled_form_pdf("cache_form.pdf")
    try:
        drawn = _field_dark(src)
    finally:
        dc.close_all()
    # An empty field still draws its border (~3–4k dark px at scale 2); the
    # typed value adds the glyphs on top. A blank render is 0.
    assert drawn > 4500, \
        f"only {drawn} dark px in the field — the filled value was not drawn"
    return f"the field and its value are drawn ({drawn} dark px)"


def test_stale_blank_widget_appearance_is_recovered_on_screen():
    """Some fillers write /V and leave the old blank /AP behind."""
    from pathlib import Path

    import pikepdf
    from tools.printing.content import prepare_print_pdf

    _filled_form_pdf("stale_screen_seed.pdf")
    blank = os.path.join(_TMP, "blank_stale_screen_seed.pdf")
    stale = os.path.join(_TMP, "stale_screen.pdf")
    missing = os.path.join(_TMP, "missing_screen_appearance.pdf")
    printed = os.path.join(_TMP, "stale_screen_print.pdf")
    with pikepdf.open(blank) as pdf:
        pdf.Root.AcroForm.NeedAppearances = False
        page = pdf.pages[0]
        widget = page.Annots[0]
        field = pdf.make_indirect(pikepdf.Dictionary(
            Kids=pikepdf.Array([widget]), V=pikepdf.String("Firma Muster GmbH")))
        for key in ("/FT", "/T", "/Ff", "/DA"):
            field[key] = widget[key]
            del widget[key]
        del widget["/V"]
        widget.Parent = field
        pdf.Root.AcroForm.Fields = pikepdf.Array([field])
        pdf.save(stale)
        del widget.AP["/N"]
        pdf.save(missing)
    original = Path(stale).read_bytes()
    empty_ink = _field_dark(blank)
    prepare_print_pdf(stale, printed)
    assert _field_dark(printed) > empty_ink + 500
    assert _field_dark(stale) > empty_ink + 500
    assert _field_dark(missing) > empty_ink + 500
    assert Path(stale).read_bytes() == original


def test_recovering_a_widget_preserves_other_authored_appearances():
    """Regenerating the whole form would replace a sibling's vector artwork."""
    import pikepdf
    from tools.render.raster import render_window

    blank = os.path.join(_TMP, "two_widgets_blank.pdf")
    c = canvas.Canvas(blank, pagesize=A4)
    for name, y in (("fix", 700), ("keep", 600)):
        c.acroForm.textfield(name=name, x=60, y=y, width=300, height=24)
    c.showPage()
    c.save()
    stale = os.path.join(_TMP, "two_widgets_stale.pdf")
    with pikepdf.open(blank) as pdf:
        pdf.Root.AcroForm.NeedAppearances = False
        fix, keep = pdf.pages[0].Annots
        fix.V = keep.V = pikepdf.String("Firma Muster GmbH")
        keep.AP.N.write(b"/Tx BMC 1 0 0 rg 10 5 20 14 re f EMC")
        pdf.save(stale)
    # Sample the authored red artwork through a viewport-sized tile.
    tile = render_window(stale, 0, 596, 842, box=(60, 218, 300, 24))
    assert tile.pixelColor(20, 12).getRgb() == (255, 0, 0, 255)
    assert _field_dark(stale) > _field_dark(blank) + 500


def test_every_render_path_opens_documents_the_same_way():
    """The form environment has to be set up before any page handle is taken,
    which is not something to remember at nineteen separate call sites — get
    it wrong at one and that one renders filled forms as empty ones, which is
    how this started. Structural, so a twentieth cannot reintroduce it."""
    import ast, pathlib

    offenders = []
    exempt = 0
    for path in sorted(pathlib.Path("tools").rglob("*.py")):
        if path.name == "document_cache.py":
            continue        # the one place allowed to call the constructor
        source = path.read_text()
        lines = source.split("\n")
        tree = ast.parse(source, str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if (isinstance(fn, ast.Attribute) and fn.attr == "PdfDocument"
                    and isinstance(fn.value, ast.Name)
                    and "pdfium" in fn.value.id):
                # There is one honest reason to open without forms, and it has
                # to say so on the line: forms.py measures the page as a
                # printer draws it, to check that flattening really baked the
                # values in. Marking it keeps that deliberate and rare rather
                # than making the rule advisory.
                if "no-forms:" in lines[node.lineno - 1]:
                    exempt += 1
                    continue
                offenders.append(f"{path}:{node.lineno}")
    assert not offenders, (
        "documents opened without the form environment:\n  "
        + "\n  ".join(offenders))
    assert exempt <= 1, (
        f"{exempt} places now opt out of form support; each one renders a "
        "filled form as empty and needs to be worth it")
    return f"every render path goes through open_document() ({exempt} marked exception)"
