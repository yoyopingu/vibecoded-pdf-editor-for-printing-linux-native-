"""Page progress follows the print job's actual range and processing stages."""
import os

from tools.printing import spool
from tools.printing.progress import PageProgress
from tools.viewer.model import PageModel
from tests.support import FX, _TMP


def test_vector_print_reports_original_pages_in_job_order():
    from subprocess import CompletedProcess
    from unittest.mock import patch

    updates = []
    messages = []
    original = spool._run_capturing
    gs = spool.ghostscript_binary()

    def run(command, timeout):
        if command[0] == "lp":
            return CompletedProcess(command, 0)
        return original(command, timeout)

    with patch.object(spool, "_run_capturing", side_effect=run):
        spool.print_via_gs(FX["normal"], PageModel(5), [3, 1], 1,
                           "auto", True, False, "long", "test",
                           spool.FIT, "A4", 0, messages.append,
                           page_progress=updates.append)
    assert all(isinstance(update, PageProgress) for update in updates)
    for phase in ("collect", "layout", *(("normalize",) if gs else ())):
        events = [e for e in updates if e.phase == phase]
        assert [(e.page, e.position, e.total, e.completed) for e in events] == [
            (4, 1, 2, 0), (4, 1, 2, 1), (2, 2, 2, 0), (2, 2, 2, 1)]
        if phase == "normalize":
            assert [e.steps for e in events] == [0, 1, 0, 1]


def test_bitmap_print_reports_render_steps_and_pdf_output():
    updates = []
    pages = [2, 0]
    rendered, skipped = spool.prerender_for_qt(
        FX["normal"], PageModel(5), pages, "auto", spool.FIT, 0,
        "A4", 30, 0, lambda _msg: None, page_progress=updates.append)
    assert not skipped
    events = [e for e in updates if e.phase == "render"]
    assert [(e.page, e.completed, e.steps) for e in events] == [
        (3, 0, 0), (3, 1, 2), (3, 2, 2), (1, 0, 0), (1, 1, 2), (1, 2, 2)]
    out = os.path.join(_TMP, "print_progress.pdf")
    spool.write_raster_pdf(rendered, out, 30, pages=pages, page_progress=updates.append)
    assert [(e.page, e.completed) for e in updates if e.phase == "output"] == [
        (3, 0), (3, 1), (1, 0), (1, 1)]
    for image, *_ in rendered:
        image.close()


def test_booklet_layout_reports_each_output_face():
    from tools.printing.handling import build_booklet_pdf

    updates = []

    class Reporter:
        __call__ = staticmethod(updates.append)

        def check(self):
            pass

    out = os.path.join(_TMP, "booklet_progress.pdf")
    assert build_booklet_pdf(FX["normal"], [0], (595, 842), "left",
                             "both", 1, 1, False, out, Reporter()) == 2
    assert [(e.page, e.completed, e.sheet) for e in updates
            if isinstance(e, PageProgress)] == [
                (1, 0, True), (1, 1, True), (2, 0, True), (2, 1, True)]
