"""Printing: bitmap behavior."""
import os
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
import pypdfium2 as pdfium
from tools.jobs import null_progress
from tests.support import _TMP, _app
from tests.printing_support import _print_dialog


def test_the_qt_print_path_actually_runs():
    """It had `QPrinter.PageSize.A4` in it, which is PyQt5 — PyQt6 moved those
    ids to QPageSize.PageSizeId. Every print through this function raised
    AttributeError before it drew anything.

    Nothing caught it because nothing reached it: the function was the fallback
    for a failed Ghostscript run, so on a working machine it never executed.
    "Als Bitmap drucken" routes here deliberately, which is how it surfaced.

    Runs the real function against a QPrinter aimed at a PDF file, so the whole
    body executes — the page size, the duplex and colour calls, and the painter
    loop — rather than only the one line that was wrong.
    """
    import PyQt6.QtPrintSupport as QtPS
    from PyQt6.QtPrintSupport import QPrinter
    from PyQt6.QtGui import QPageLayout
    from PIL import Image

    tab, dlg = _print_dialog(n_pages=2, name="qtpath.pdf")
    out = os.path.join(_TMP, "qt_path_out.pdf")
    real_qprinter = QtPS.QPrinter

    def _to_file(*a, **k):
        """A QPrinter aimed at a file, so this runs with no hardware.

        A factory rather than a subclass: a Python class deriving from a Qt
        one leaves an object whose C++ half is freed before the Python half at
        interpreter shutdown, which is the teardown segfault tools/app.py
        already carries a comment about. Nothing here needs to override
        anything — only to hand back a printer pointed somewhere harmless.
        """
        p = real_qprinter(*a, **k)
        p.setOutputFormat(real_qprinter.OutputFormat.PdfFormat)
        p.setOutputFileName(out)
        return p

    # The code under test reads its enums off the same name it constructs.
    for _enum in ("PrinterMode", "DuplexMode", "ColorMode", "OutputFormat"):
        setattr(_to_file, _enum, getattr(real_qprinter, _enum))

    failures = []
    dlg._on_print_failed = lambda msg: failures.append(msg)
    finished = []
    dlg._finish = lambda *a: finished.append(a)

    rendered = [(Image.new("RGB", (600, 850), "white"),
                 QPageLayout.Orientation.Portrait, 600, 850) for _ in range(2)]
    QtPS.QPrinter = _to_file
    try:
        dlg._qt_send_to_printer(rendered, [], [0, 1], 1, "auto", True,
                                False, "long", "none", "A4", 0)
        from unittest.mock import Mock, patch
        missing_printer = Mock()
        missing_printer.isNull.return_value = True
        with patch.object(QtPS.QPrinterInfo, "printerInfo", return_value=missing_printer):
            dlg._qt_send_to_printer(rendered, [], [0, 1], 1, "auto", True,
                                    False, "long", "missing-queue", "A4", 0)
        assert len(finished) == 1, "Qt silently sent the job to a different printer"
        assert failures and "missing-queue" in failures.pop()
    finally:
        QtPS.QPrinter = real_qprinter
        dlg.close(); dlg.deleteLater(); tab.deleteLater(); _app.processEvents()

    assert not failures, f"the Qt print path failed: {failures}"
    assert finished, "the job never reported itself finished"
    assert os.path.exists(out) and os.path.getsize(out) > 0, \
        "the Qt path produced no output at all"
    assert len(PdfReader(out).pages) == 2, \
        f"expected 2 pages, got {len(PdfReader(out).pages)}"
    return "the Qt/bitmap path runs end to end and spools both pages"


def test_bitmap_mono_uses_bounded_file_handoff_and_writes_gray_pdf():
    from PIL import Image
    from tools.printing.dialog import _stage_raster_item
    from tools.printing.spool import prerender_for_qt, write_raster_pdf, FIXED
    from tools.viewer.model import PageModel
    from tools.ghostscript import unlink

    src = os.path.join(_TMP, "bitmap_mono_stream.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    for colour in ((1, 0, 0), (0, 0, 1)):
        c.setFillColorRGB(*colour)
        c.rect(0, 0, A4[0], A4[1], fill=1, stroke=0)
        c.showPage()
    c.save()

    work = []
    files = []
    try:
        rendered, skipped = prerender_for_qt(
            src, PageModel(2), [0, 1], "mono", FIXED, 1, "A4", 72, 0,
            null_progress(), on_page=lambda item: files.append(
                _stage_raster_item(item, work)))
        assert not skipped
        assert rendered == [], "renderer retained the whole job instead of streaming"
        assert len(files) == 2
        for path, _orient, _w, _h in files:
            assert isinstance(path, str)
            with Image.open(path) as image:
                assert image.mode == "L"

        out = os.path.join(_TMP, "bitmap_mono_stream_out.pdf")
        write_raster_pdf(files, out, 72, pages=[0, 1], report=null_progress())
        with pdfium.PdfDocument(out) as doc:
            page = doc[0]
            try:
                bitmap = page.render(scale=0.25)
                image = bitmap.to_pil().convert("RGB")
                bitmap.close()
            finally:
                page.close()
        assert all(r == g == b for r, g, b in image.getdata())
    finally:
        unlink(*work)




def test_a_bitmap_staging_failure_fails_the_whole_job():
    from tools.printing.spool import FIT, prerender_for_qt
    from tools.viewer.model import PageModel

    src = os.path.join(_TMP, "bitmap_staging_failure.pdf")
    pdf = canvas.Canvas(src, pagesize=A4)
    for _ in range(2):
        pdf.drawString(100, 100, "page")
        pdf.showPage()
    pdf.save()
    staged = []

    def stage(item):
        if staged:
            raise OSError("no space left")
        staged.append(item)

    try:
        prerender_for_qt(src, PageModel(2), [0, 1], "auto", FIT, 0, "A4",
                        30, 0, null_progress(), on_page=stage)
    except OSError as exc:
        assert "no space left" in str(exc)
    else:
        raise AssertionError("an incomplete print job was reported as ready")
    finally:
        for image, *_ in staged:
            image.close()


def test_bitmap_print_sends_the_selected_cups_tray_at_fixed_size():
    from subprocess import CompletedProcess
    from unittest.mock import patch
    from tests.support import _wait_for
    from tools.printing import dialog, spool

    tab, dlg = _print_dialog(1, "bitmap_cups_tray.pdf")
    sent = []
    failures = []

    def accept(cmd, **kwargs):
        assert cmd[:3] == ["lp", "-d", "press"]
        options = [cmd[i + 1] for i, value in enumerate(cmd) if value == "-o"]
        assert "media-source=tray-2" in options
        assert "media=A4" in options
        assert "print-scaling=none" in options
        with PdfReader(cmd[-1]) as pdf:
            page = pdf.pages[0]
            assert abs(float(page.mediabox.width) - A4[0]) < 1
            assert abs(float(page.mediabox.height) - A4[1]) < 1
            assert page.images, "lp received a PDF without bitmap artwork"
        sent.append(cmd)
        return CompletedProcess(cmd, 0, stdout="request id is press-1", stderr="")

    try:
        # Keep capability discovery separate from the handoff under test.
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(dialog.PDF_PRINTER))
        assert _wait_for(dlg._preview.ready_for_print)
        dlg.printer_combo.blockSignals(True)
        dlg.printer_combo.addItem("press", "press")
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData("press"))
        dlg.printer_combo.blockSignals(False)
        dlg.paper_combo.setCurrentIndex(dlg.paper_combo.findData("A4"))
        dlg.source_combo.addItem("Tray 2", "tray-2")
        dlg.source_combo.setCurrentIndex(dlg.source_combo.findData("tray-2"))
        dlg._source_keyword = "media-source"
        dlg.bitmap_check.setChecked(True)
        dlg.bitmap_dpi.setCurrentIndex(dlg.bitmap_dpi.findData(150))
        dlg._print_failed.connect(failures.append)
        dlg._print_finished.disconnect()
        finished = []
        dlg._print_finished.connect(lambda *args: finished.append(args))
        with patch("shutil.which", return_value="/usr/bin/lp"), \
                patch.object(spool, "_run_capturing", side_effect=accept), \
                patch.object(dialog, "print_via_gs") as vector:
            dlg._do_print()
            assert _wait_for(lambda: finished or failures), "printer handoff never finished"
            vector.assert_not_called()
        assert not failures, failures
        assert len(sent) == 1
    finally:
        dlg.accept()
        dlg.deleteLater()
        tab.deleteLater()
        _app.processEvents()
