"""Exercise the dialog's real imposed PDF output, including form filtering."""
import os
import pypdfium2 as pdfium
from pypdf import PdfReader
from reportlab.pdfgen import canvas
from tests.support import _TMP, _app, _wait_for
from tests.printing_support import _form_pdf
from tools.render.document_cache import PDFIUM_LOCK
from tools.printing.dialog import PrintDialog, PDF_PRINTER
from tools.printing.content import FORM_FIELDS_ONLY
from tools.viewer.tab import PdfTab


def test_imposed_pdf_keeps_fields_and_sheet_orientation():
    src = _form_pdf('imposed_fields.pdf')
    tab = PdfTab(src)
    dlg = PrintDialog(src, tab.model, tab)
    completed, failed = [], []
    dlg._print_finished.disconnect()
    dlg._print_failed.disconnect()
    dlg._print_finished.connect(lambda *args: completed.append(args))
    dlg._print_failed.connect(failed.append)
    try:
        assert _wait_for(lambda: dlg.printer_combo.findData('none') < 0)
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(PDF_PRINTER))
        paper_i = dlg.paper_combo.findData('A4')
        if paper_i < 0:
            dlg.paper_combo.addItem('A4', 'A4')
            paper_i = dlg.paper_combo.findData('A4')
        dlg.paper_combo.setCurrentIndex(paper_i)
        dlg.comments_combo.setCurrentIndex(dlg.comments_combo.findData(FORM_FIELDS_ONLY))
        # An explicit portrait setting must not turn a booklet spread back
        # into portrait during the downstream Print to PDF pass.
        dlg._set_orient_idx(1)
        for mode, faces in ((1, 1), (2, 1), (3, 2)):
            dlg._set_printing(False)
            dlg._handling_bar.setCurrentIndex(mode)
            dlg.poster_pct.setValue(100)
            dlg.poster_overlap.setValue(0)
            dlg.poster_cutmarks.setChecked(False)
            dlg.poster_labels.setChecked(False)
            dlg.nup_border.setChecked(False)
            dlg.nup_rotate.setChecked(False)
            dlg.booklet_rotate.setChecked(False)
            out = os.path.join(_TMP, f'imposed_fields_{mode}.pdf')
            dlg._ask_print_pdf_path = lambda: out
            before = len(completed)
            dlg._do_print()
            assert _wait_for(lambda: len(completed) > before or failed, timeout=20)
            assert not failed, failed
            with PdfReader(out) as reader:
                assert len(reader.pages) == faces
                box = reader.pages[0].mediabox
                assert (box.width > box.height) == (mode == 3)
            with PDFIUM_LOCK:
                with pdfium.PdfDocument(out) as doc:
                    page = doc[0]
                    try:
                        bm = page.render(scale=1.5)
                        image = bm.to_pil().convert('L')
                        bm.close()
                    finally:
                        page.close()
            assert sum(v < 200 for v in image.get_flattened_data()) > 200, (
                'form-field content erased after imposition', mode)
            dlg._close_progress()
    finally:
        dlg.close()
        tab.deleteLater()
        _app.processEvents()


def test_poster_auto_orientation_and_physical_fit():
    import shutil
    import subprocess
    from unittest import mock
    src = os.path.join(_TMP, 'poster_auto_orientation.pdf')
    c = canvas.Canvas(src)
    for w, h, colour in ((250, 400, (1, 0, 0)), (400, 250, (0, 0, 1))):
        c.setPageSize((w, h))
        c.setFillColorRGB(*colour)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.showPage()
    c.save()
    tab = PdfTab(src)
    dlg = PrintDialog(src, tab.model, tab)
    completed, failed = [], []
    dlg._print_finished.disconnect()
    dlg._print_failed.disconnect()
    dlg._print_finished.connect(lambda *args: completed.append(args))
    dlg._print_failed.connect(failed.append)
    try:
        assert _wait_for(lambda: dlg.printer_combo.findData(PDF_PRINTER) >= 0)
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(PDF_PRINTER))
        key = 'Custom.200x300'
        paper_i = dlg.paper_combo.findData(key)
        if paper_i < 0:
            dlg.paper_combo.addItem('200 × 300 pt', key)
            paper_i = dlg.paper_combo.findData(key)
        dlg.paper_combo.setCurrentIndex(paper_i)
        dlg.by_page_size_check.setChecked(False)
        dlg._set_orient_idx(0)
        dlg._handling_bar.setCurrentIndex(1)
        dlg.poster_pct.setValue(100)
        dlg.poster_overlap.setValue(0)
        dlg.poster_cutmarks.setChecked(False)
        dlg.poster_labels.setChecked(False)
        expected = [(300, 200), (300, 200), (200, 300), (200, 300)]
        for bitmap in (False, True):
            dlg._set_printing(False)
            dlg.bitmap_check.setChecked(bitmap)
            out = os.path.join(_TMP, f'poster_auto_orientation_{bitmap}.pdf')
            dlg._ask_print_pdf_path = lambda out=out: out
            before = len(completed)
            dlg._do_print()
            assert _wait_for(lambda: len(completed) > before or failed, timeout=20)
            assert not failed, failed
            with PdfReader(out) as reader:
                sizes = [(round(float(page.mediabox.width)),
                          round(float(page.mediabox.height))) for page in reader.pages]
            assert sizes == expected, (bitmap, sizes)
            dlg._close_progress()

        dlg.bitmap_check.setChecked(False)
        dlg._set_printing(False)
        dlg.printer_combo.blockSignals(True)
        try:
            printer_i = dlg.printer_combo.findData('test-printer')
            if printer_i < 0:
                dlg.printer_combo.addItem('Test printer', 'test-printer')
                printer_i = dlg.printer_combo.findData('test-printer')
            dlg.printer_combo.setCurrentIndex(printer_i)
        finally:
            dlg.printer_combo.blockSignals(False)
        dlg._hw_margin_mm = 3.0
        physical_out = os.path.join(_TMP, 'poster_auto_physical_out.pdf')
        captured = []

        def capture(cmd, timeout, progress=None):
            shutil.copy(cmd[-1], physical_out)
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '', '')

        real_which = shutil.which
        before = len(completed)
        with mock.patch('tools.printing.spool._run_reported', side_effect=capture), \
                mock.patch('shutil.which', side_effect=lambda name: (
                    '/usr/bin/lp' if name == 'lp' else real_which(name))):
            dlg._do_print()
            assert _wait_for(lambda: len(completed) > before or failed, timeout=20)
        assert not failed, failed
        assert len(captured) == 1
        options = [captured[0][i + 1] for i, value in enumerate(captured[0])
                   if value == '-o']
        assert 'print-scaling=fit' in options, options
        assert 'fit-to-page' in options, options
        with PdfReader(physical_out) as reader:
            physical_sizes = [(round(float(page.mediabox.width)),
                               round(float(page.mediabox.height)))
                              for page in reader.pages]
        assert physical_sizes == [(200, 300)] * 4, physical_sizes
    finally:
        dlg._close_progress()
        dlg.close()
        tab.deleteLater()
        _app.processEvents()


def test_nup_auto_rotate_changes_real_output():
    import shutil
    import subprocess
    from unittest import mock
    from PIL import ImageChops

    src = os.path.join(_TMP, 'nup_auto_rotate.pdf')
    c = canvas.Canvas(src, pagesize=(400, 200))
    c.setFillColorRGB(1, 0, 0)
    c.rect(0, 0, 200, 200, fill=1, stroke=0)
    c.setFillColorRGB(0, 0, 1)
    c.rect(200, 0, 200, 200, fill=1, stroke=0)
    c.showPage()
    c.save()
    tab = PdfTab(src)
    dlg = PrintDialog(src, tab.model, tab)
    completed, failed = [], []
    dlg._print_finished.disconnect()
    dlg._print_failed.disconnect()
    dlg._print_finished.connect(lambda *args: completed.append(args))
    dlg._print_failed.connect(failed.append)

    def render(path):
        with PDFIUM_LOCK:
            with pdfium.PdfDocument(path) as doc:
                page = doc[0]
                try:
                    bm = page.render(scale=1)
                    image = bm.to_pil().convert('RGB').copy()
                    bm.close()
                    return image
                finally:
                    page.close()

    try:
        assert _wait_for(lambda: dlg.printer_combo.findData(PDF_PRINTER) >= 0)
        dlg.printer_combo.setCurrentIndex(dlg.printer_combo.findData(PDF_PRINTER))
        paper_i = dlg.paper_combo.findData('A4')
        if paper_i < 0:
            dlg.paper_combo.addItem('A4', 'A4')
            paper_i = dlg.paper_combo.findData('A4')
        dlg.paper_combo.setCurrentIndex(paper_i)
        dlg.by_page_size_check.setChecked(False)
        dlg._set_orient_idx(1)
        dlg._handling_bar.setCurrentIndex(2)
        dlg.nup_count.setCurrentIndex(dlg.nup_count.findData(4))
        # In a landscape grid this wide source already fits in its original
        # orientation. The same checkbox reports that no turn was needed.
        dlg._set_orient_idx(2)
        dlg.nup_rotate.setChecked(True)
        assert _wait_for(lambda: dlg._preview.ready_for_print())
        assert not dlg._preview._sheets()[0].slots[0].rotate
        assert "Keine Drehung erforderlich" in dlg._preview._info_lbl.text()
        dlg._set_orient_idx(1)
        dlg.nup_rotate.setChecked(False)
        images = {}
        areas = {}
        for enabled in (False, True):
            dlg._set_printing(False)
            if dlg.nup_rotate.isChecked() != enabled:
                dlg.nup_rotate.click()
            assert dlg.nup_rotate.isChecked() is enabled
            assert _wait_for(lambda: dlg._preview.ready_for_print())
            slot = dlg._preview._sheets()[0].slots[0]
            assert slot.rotate is enabled
            assert ("Automatisch gedrehte Seiten: 1" in dlg._preview._info_lbl.text()) is enabled
            areas[enabled] = slot.rect[2] * slot.rect[3]
            out = os.path.join(_TMP, f'nup_auto_rotate_{enabled}.pdf')
            dlg._ask_print_pdf_path = lambda out=out: out
            before = len(completed)
            dlg._do_print()
            assert _wait_for(lambda: len(completed) > before or failed, timeout=20)
            assert not failed, failed
            images[enabled] = render(out)
            dlg._close_progress()
        assert areas[True] > areas[False] * 2
        assert ImageChops.difference(images[False], images[True]).getbbox() is not None

        dlg._close_progress()
        dlg._set_printing(False)
        dlg.printer_combo.blockSignals(True)
        try:
            printer_i = dlg.printer_combo.findData('test-printer')
            if printer_i < 0:
                dlg.printer_combo.addItem('Test printer', 'test-printer')
                printer_i = dlg.printer_combo.findData('test-printer')
            dlg.printer_combo.setCurrentIndex(printer_i)
        finally:
            dlg.printer_combo.blockSignals(False)
        dlg._hw_margin_mm = 3.0
        physical_images = {}
        for enabled in (False, True):
            dlg._set_printing(False)
            dlg.nup_rotate.setChecked(enabled)
            physical_out = os.path.join(_TMP, f'nup_auto_physical_{enabled}.pdf')
            captured = []

            def capture(cmd, timeout, progress=None):
                shutil.copy(cmd[-1], physical_out)
                captured.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, '', '')

            real_which = shutil.which
            before = len(completed)
            with mock.patch('tools.printing.spool._run_reported', side_effect=capture), \
                    mock.patch('shutil.which', side_effect=lambda name: (
                        '/usr/bin/lp' if name == 'lp' else real_which(name))):
                dlg._do_print()
                assert _wait_for(lambda: len(completed) > before or failed, timeout=20)
            assert not failed, failed
            assert len(captured) == 1
            physical_images[enabled] = render(physical_out)
            dlg._close_progress()
        assert ImageChops.difference(
            physical_images[False], physical_images[True]).getbbox() is not None
    finally:
        dlg._close_progress()
        dlg.close()
        tab.deleteLater()
        _app.processEvents()
