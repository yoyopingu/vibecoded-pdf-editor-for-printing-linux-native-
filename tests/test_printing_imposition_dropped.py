"""An imposed job's unreadable pages must be named, not vanish silently."""
import os
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from tests.support import _TMP, _app, _wait_for
from tools.printing.dialog import PrintDialog, PDF_PRINTER
from tools.viewer.tab import PdfTab


def test_imposed_job_names_the_pages_the_subset_could_not_read():
    """A page the subset step cannot read never reaches the imposed sheet —
    and the result's page count cannot carry it, because that count is
    sheets, not source positions. The job used to drop such pages in
    silence; the dropped positions now travel beside the result and are
    named beside the sent count."""
    src = os.path.join(_TMP, "imposed_dropped_src.pdf")
    c = canvas.Canvas(src, pagesize=A4)
    for i in range(2):
        c.setFont("Helvetica", 90)
        c.drawCentredString(300, 400, f"P{i+1}")
        c.showPage()
    c.save()

    tab = PdfTab(src)
    dlg = PrintDialog(src, tab.model, tab)
    completed, failed = [], []
    dlg._print_failed.disconnect()
    dlg._print_failed.connect(failed.append)
    # The real _finish stays connected: it is what puts the dropped page on
    # the status line, and the status line is part of what this test checks.
    # A recorder joins it and sees the same result the operator would get.
    dlg._print_finished.connect(lambda *args: completed.append(args))
    try:
        assert _wait_for(lambda: dlg.printer_combo.findData("none") < 0)
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(PDF_PRINTER))
        paper_i = dlg.paper_combo.findData("A4")
        if paper_i < 0:
            dlg.paper_combo.addItem("A4", "A4")
            paper_i = dlg.paper_combo.findData("A4")
        dlg.paper_combo.setCurrentIndex(paper_i)
        dlg._handling_bar.setCurrentIndex(2)      # Mehrere: two pages, one sheet
        # The second displayed page's source file is gone: the subset step
        # cannot read it, and the sheet is built from what is left.
        dlg.model.foreign_src[dlg.model.order[1]] = (
            os.path.join(_TMP, "gone.pdf"), 0)
        out = os.path.join(_TMP, "imposed_dropped_out.pdf")
        dlg._ask_print_pdf_path = lambda: out
        dlg._after_print_close = lambda: None
        dlg._do_print()
        assert _wait_for(lambda: completed or failed, timeout=30)
        assert not failed, failed
        pages, copies, skipped, dropped = completed[0]
        assert list(skipped) == [], \
            f"the imposed file's own count must stay clean: {completed[0]}"
        assert list(dropped) == [2], \
            f"the subset's skipped pages must travel with the result: {completed[0]}"
        text = dlg.status_lbl.text()
        assert "[2]" in text, f"the dropped page must be named: {text}"
    finally:
        dlg.close()
        tab.deleteLater()
        _app.processEvents()