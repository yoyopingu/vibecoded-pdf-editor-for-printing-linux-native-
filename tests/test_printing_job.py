"""The print worker, driven without a dialog: which path a request takes, and
what each path is told. No Qt widgets and no printer."""
import os
from contextlib import contextmanager
from unittest.mock import patch

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from tests.support import FX, _TMP
from tools.printing import job as job_mod
from tools.printing import spool
from tools.printing.content import DOCUMENT, FORM_FIELDS_ONLY
from tools.printing.job import JobReporter, PrintJob, PrintRequest
from tools.printing.spool import FIT, FIXED, SHRINK
from tools.render.document_cache import PDFIUM_LOCK
from tools.viewer.model import PageModel

OPTS = {"tile_pct": 200, "overlap_mm": 3, "cut_marks": True, "labels": False,
        "count": 4, "order": "h", "border": True, "nup_rotate": True,
        "side": "both", "bind": "left", "sheet_from": 1, "sheet_to": 2,
        "booklet_rotate": True, "page_count": 5}


class _Job:
    cancelled = False

    def __init__(self):
        self.events = []

    def emit_data(self, event):
        self.events.append(event)

    def cancel(self):
        self.cancelled = True

    def named(self, kind):
        return [args for name, args in self.events if name == kind]


def _request(**changes):
    values = dict(
        pdf_path=FX["normal"], model=PageModel(5), pages=[0, 1],
        printer_name="press", copies=1, collate=True, duplex=False,
        duplex_edge="long", color_mode="auto", paper_source=None,
        paper_key="A4", orient_idx=0, scale_idx=FIT, scale_pct=100,
        comments_forms=DOCUMENT, handling="size", handling_opts=OPTS,
        as_bitmap=False, raster_dpi=36, hw_margin_mm=3.0, save_pdf=None)
    values.update(changes)
    return PrintRequest(**values)


def _run(request, **patches):
    job = _Job()
    patches.setdefault("print_via_gs", spool.print_via_gs)
    with patch("shutil.which", return_value="/usr/bin/lp"), \
            patch.multiple(job_mod, **patches):
        PrintJob(request, JobReporter())(job)
    return job


def _sheet_pdf(name, size, inset=0):
    path = os.path.join(_TMP, name)
    c = canvas.Canvas(path, pagesize=size)
    c.rect(inset, inset, size[0] - 2 * inset, size[1] - 2 * inset, fill=1, stroke=0)
    c.showPage()
    c.save()
    return path


@contextmanager
def _lp():
    """Collect lp's options and the size of the page it was given."""
    sent = []

    def accept(cmd, _timeout, _report):
        with PdfReader(cmd[-1]) as reader:
            box = reader.pages[0].mediabox
            size = float(box.width), float(box.height)
        sent.append(([cmd[i + 1] for i, x in enumerate(cmd) if x == "-o"], size))
        return type("Result", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    with patch.object(spool, "_run_reported", side_effect=accept), \
            patch.object(spool, "media_for_tray", return_value=""):
        yield sent


def test_imposed_sheets_are_only_scaled_again_for_a_physical_poster():
    """The page is already the sheet, so a second fit would shrink it. Poster
    tiles are the exception: their edges carry artwork into the margin the
    printer cannot reach. A file has no such margin."""
    out = os.path.join(_TMP, "job_imposed.pdf")
    # The poster is landscape because that needs six sheets instead of nine.
    for handling, landscape in (("poster", True), ("nup", False), ("booklet", True)):
        for save_pdf in (None, out):
            calls = []

            def record(path, model, pages, *args, **kwargs):
                with PdfReader(path) as reader:
                    assert len(reader.pages) == len(pages) == len(model.order)
                calls.append((args, kwargs))
                return []

            request = _request(handling=handling, save_pdf=save_pdf,
                               scale_idx=SHRINK, scale_pct=70,
                               comments_forms=FORM_FIELDS_ONLY)
            with patch.object(spool, "build_print_pdf", side_effect=record):
                job = _run(request, print_via_gs=record)
            assert job.named("finished"), job.events
            (args, kwargs), = calls
            scale = kwargs["scale_idx"] if save_pdf else args[6]
            orient = kwargs["orient_idx"] if save_pdf else args[8]
            assert scale == (FIT if handling == "poster" and not save_pdf else FIXED)
            assert kwargs["scale_pct"] == 100
            assert orient == (2 if landscape else 1), handling
            # "Fields only" a second time would erase the finished sheet.
            assert kwargs["comments_forms"] == DOCUMENT


def test_a_bitmap_never_goes_through_ghostscript():
    """Ghostscript resolves the fonts a second time, which is the substitution
    the operator ticked "Als Bitmap" to get away from."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError("the vector path ran for a bitmap job")

    with _lp() as sent, patch.object(spool, "ghostscript_binary", forbidden):
        job = _run(_request(as_bitmap=True, paper_source=("media-source", "tray-2")),
                   print_via_gs=forbidden)
    assert job.named("finished") and not job.named("failed"), job.events
    assert len(sent) == 1


def test_a_vector_failure_retries_as_bitmap_only_before_the_handoff():
    def fail(*args, **_kwargs):
        reporter = next(a for a in args if isinstance(a, JobReporter))
        if handoff:
            reporter.begin_handoff()
        raise RuntimeError("spooler trouble")

    for handoff in (False, True):
        with _lp() as sent:
            job = _run(_request(paper_source=("media-source", "tray-2")),
                       print_via_gs=fail)
        if handoff:
            assert not sent, "a job lp may already have was sent again"
            assert "Druckerwarteschlange" in job.named("failed")[0][0]
        else:
            assert len(sent) == 1 and job.named("finished"), job.events


def test_a_bitmap_for_a_tray_keeps_fit_when_only_the_queue_knows_the_paper():
    """Both paths left the size to the printer, but only the vector one also
    left it the fitting: a bitmap of an A3 page came out cropped on A4."""
    src = _sheet_pdf("job_a3.pdf", (842, 1191))
    for scale, option in ((FIT, "print-scaling=fit"), (SHRINK, "print-scaling=auto-fit"),
                          (FIXED, "print-scaling=none")):
        for bitmap in (False, True):
            for paper in ("", "A4"):
                with _lp() as sent, patch.object(spool, "ghostscript_binary", return_value=None):
                    job = _run(_request(
                        pdf_path=src, model=PageModel(1), pages=[0], scale_idx=scale,
                        paper_key=paper, as_bitmap=bitmap,
                        paper_source=("media-source", "tray-2")))
                assert not job.named("failed"), job.events
                (options, size), = sent
                if not paper:
                    assert option in options, (scale, bitmap, options)
                    assert abs(size[0] - 842) < 3, "the page lost its own size"
                elif bitmap:
                    assert "print-scaling=none" in options, "fitted twice"


def test_a_percentage_without_paper_scales_the_page_on_every_path():
    """Vector output made a 50 % page half as big. The bitmap kept the full
    page around the smaller picture, and cut a 200 % one off at its edges."""
    src = _sheet_pdf("job_percent.pdf", (200, 300), inset=20)
    for pct in (50, 200):
        for bitmap in (False, True):
            out = os.path.join(_TMP, f"job_percent_{pct}_{bitmap}.pdf")
            job = _run(_request(
                pdf_path=src, model=PageModel(1), pages=[0], save_pdf=out,
                paper_key="", scale_idx=FIXED, scale_pct=pct, as_bitmap=bitmap,
                raster_dpi=72, hw_margin_mm=0.0))
            assert job.named("finished"), job.events
            with PDFIUM_LOCK, pdfium.PdfDocument(out) as doc:
                page = doc[0]
                size = page.get_size()
                image = page.render(scale=1).to_pil().convert("L")
                page.close()
            assert abs(size[0] - 2 * pct) < 2 and abs(size[1] - 3 * pct) < 2, (bitmap, size)
            box = image.point(lambda v: 255 if v < 128 else 0).getbbox()
            assert abs(box[0] - 0.2 * pct) < 3, (bitmap, pct, box)
            assert abs(box[2] - 1.8 * pct) < 3, (bitmap, pct, box)


def test_large_page_images_are_not_dropped():
    """An A3 page at 600 dpi passes Qt's 256 MB reader limit and came back as
    a null image: the sheet went out blank and the job was reported as sent.
    Lowered limits stand in for the size."""
    from PyQt6.QtGui import QImageReader
    from tools.render.images import pil_to_qimage

    path = os.path.join(_TMP, "job_large.png")
    limit, bomb = QImageReader.allocationLimit(), Image.MAX_IMAGE_PIXELS
    QImageReader.setAllocationLimit(1)
    try:
        for mode, ink in (("L", 40), ("RGB", (200, 30, 40)), ("RGBA", (200, 30, 40, 255))):
            source = Image.new(mode, (900, 701), ink)
            source.save(path)
            Image.MAX_IMAGE_PIXELS = 1000
            with spool.raster_image(path) as pixels:
                image = pil_to_qimage(pixels)
            Image.MAX_IMAGE_PIXELS = bomb
            assert (image.width(), image.height()) == (900, 701)
            colour = image.pixelColor(899, 700)
            want = (40, 40, 40) if mode == "L" else (200, 30, 40)
            assert (colour.red(), colour.green(), colour.blue()) == want
    finally:
        QImageReader.setAllocationLimit(limit)
        Image.MAX_IMAGE_PIXELS = bomb


def test_the_loaded_paper_is_named_in_the_queue_s_terms():
    """A shop's label for a sheet means nothing to CUPS, and a roll that
    accepts 100-3200 mm is not loaded with a 100 mm sheet."""
    from tools import paper
    report = ("{media-size={x-dimension=33000 y-dimension=48300} media-source=tray-1}"
              "{media-size={x-dimension=29700 y-dimension=42000} media-source=tray-2}"
              "{media-size={x-dimension=1000-32000 y-dimension=1000-45000} media-source=roll}")
    known = {**paper.all_sizes(), "Hausbogen": (330 * paper.MM_TO_PT, 483 * paper.MM_TO_PT)}
    with patch.object(spool, "_ipp_queue_attributes", return_value=report), \
            patch.object(paper, "all_sizes", return_value=known), \
            patch.object(paper, "custom_sizes",
                         return_value={"Hausbogen": known["Hausbogen"]}):
        assert spool.media_for_tray("press", "tray-1") == "Custom.935.4331x1369.1339"
        assert spool.media_for_tray("press", "tray-2") == "A3"
        assert spool.media_for_tray("press", "roll") == ""


def test_published_files_keep_the_access_a_document_has():
    """The staging file is private, and stayed private once it was the
    document: Ctrl+S on a shared folder locked everybody else out."""
    from tools.viewer.tab import PdfTab

    out = os.path.join(_TMP, "job_published.pdf")
    tab = PdfTab(FX["normal"])
    try:
        for write in (lambda: spool.build_print_pdf(FX["normal"], PageModel(5), [0], out),
                      lambda: tab.save_to(out)):
            if os.path.exists(out):
                os.unlink(out)
            write()
            plain = os.path.join(_TMP, "job_plain")
            open(plain, "w").close()
            assert os.stat(out).st_mode == os.stat(plain).st_mode
            os.chmod(out, 0o664)
            write()
            assert os.stat(out).st_mode & 0o777 == 0o664, "replacing changed the access"
    finally:
        tab.deleteLater()
