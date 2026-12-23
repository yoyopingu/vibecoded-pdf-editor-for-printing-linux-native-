"""Printing: spool behavior."""
import os, shutil
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
import pypdfium2 as pdfium
from tools.jobs import null_progress
from tools.panels._colour import _colour_histogram, _hist_stats
from tests.support import FX, _TMP, _app, _open, _page_labels, _spin
from tests.printing_support import _print_dialog, _lp_options, _stub_queue


def test_print_reports_the_sheets_it_actually_sent():
    """Unreadable pages are dropped from the job, so counting the requested
    pages told the operator more sheets were coming than the printer got — while
    listing the skipped ones in the same sentence."""
    tab, dlg = _print_dialog()
    try:
        dlg._progress = None
        dlg._after_print_close = lambda: None
        # A machine with no printer queue at all has only the PDF target in
        # the list, and the dialog then opens on it — whose message carries
        # no sheet count. Which printer that is, is an environment fact, not
        # what this test is about; pin the branch it is about instead of
        # racing the enumeration for it.
        dlg._is_pdf_printer = lambda: False
        dlg._finish(list(range(10)), 2, [3, 7])
        text = dlg.status_lbl.text()
        assert "8" in text and "16" in text, \
            f"expected 8 pages x 2 copies = 16 sheets, got: {text}"
        assert "3, 7" in text or "[3, 7]" in text, f"skipped pages not named: {text}"
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()


def test_finish_names_pages_an_imposed_job_could_not_read():
    """An imposed job's unreadable pages never reach the sheet, and the
    sheet count cannot carry them — `skipped` counts against the pages the
    result is about (sheets, for an imposed job), so the dropped source
    positions travel beside it and are named beside the sent count. Folding
    them into `skipped` would have corrupted that count."""
    tab, dlg = _print_dialog()
    try:
        dlg._progress = None
        dlg._after_print_close = lambda: None
        dlg._finish(list(range(5)), 1, [], [2])
        text = dlg.status_lbl.text()
        assert "5" in text, f"the sheet count must ignore dropped pages: {text}"
        assert "[2]" in text, f"the dropped page must be named: {text}"
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()


def test_finish_distinguishes_imposed_sides_from_physical_duplex_sheets():
    tab, dlg = _print_dialog()
    try:
        dlg._progress = None
        dlg._after_print_close = lambda: None
        dlg._is_pdf_printer = lambda: False
        dlg.handling = "nup"
        dlg.duplex_check.setChecked(True)
        dlg._finish(list(range(4)), 2, [])
        text = dlg.status_lbl.text()
        assert "8" in text, text
        assert "4" in text, text
        assert "Bogen" in text and "beidseitig" in text, text

        dlg._collate_grouped.setChecked(True)
        dlg._finish(list(range(3)), 2, [])
        text = dlg.status_lbl.text()
        assert "6" in text and "auf 3 Blatt" in text, text

        dlg._finish(list(range(4)), 3, [])
        text = dlg.status_lbl.text()
        assert "12" in text and "auf 8 Blatt" in text, text
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()

