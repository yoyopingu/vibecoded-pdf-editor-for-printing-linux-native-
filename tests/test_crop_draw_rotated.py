"""Quick-crop rectangle signals and displayed-fraction mapping on rotated pages."""
import os

import pypdfium2 as pdfium
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtTest import QTest

from tests.support import FX, _TMP, _app
from tools.pagebox import crop_page_file
from tools.viewer.canvas import PdfPageCanvas


def test_canvas_quick_crop_reports_fractions_and_escape():
    canvas = PdfPageCanvas()
    canvas.resize(400, 400)
    canvas.show()
    try:
        pm = QPixmap(200, 200)
        pm.fill(Qt.GlobalColor.white)
        canvas.set_page(pm, [], 50, 50)
        got, cancelled = [], []
        canvas.crop_selected.connect(lambda *a: got.append(a))
        canvas.crop_cancelled.connect(lambda: cancelled.append(True))
        canvas.set_crop_mode(True)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(70, 70))
        QTest.mouseMove(canvas, QPoint(230, 230))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(230, 230))
        assert len(got) == 1
        assert all(abs(a - b) < .02 for a, b in zip(got[0], (.1, .1, .9, .9))), got

        canvas.set_crop_mode(True)
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        assert cancelled == [True]
        assert canvas._crop_start is None
    finally:
        canvas.close()
        canvas.deleteLater()
        _app.processEvents()


def test_crop_page_file_maps_fractions_of_a_rotated_page():
    dest = crop_page_file(FX["framed_rot90"], 0, 0, (.1, .1, .9, .9))
    try:
        src = pdfium.PdfDocument(FX["framed_rot90"])
        sw, sh = src[0].get_width(), src[0].get_height()
        src.close()
        out = pdfium.PdfDocument(dest)
        w, h = out[0].get_width(), out[0].get_height()
        out.close()
        assert abs(w - sw * .8) < max(5, sw * .03)
        assert abs(h - sh * .8) < max(5, sh * .03)
    finally:
        os.unlink(dest)


def test_crop_page_file_keeps_the_selected_pages_form_editable():
    import pikepdf
    from reportlab.pdfgen import canvas

    source = os.path.join(_TMP, "quick_crop_form.pdf")
    doc = canvas.Canvas(source, pagesize=(200, 300))
    for name in ("first", "second"):
        doc.acroForm.textfield(name=name, value=name, x=30, y=40)
        doc.showPage()
    doc.save()
    dest = crop_page_file(source, 1, 0, (.05, .05, .95, .95))
    try:
        with pikepdf.open(dest) as pdf:
            assert len(pdf.pages) == 1
            fields = pdf.Root.AcroForm.Fields
            assert [str(field.T) for field in fields] == ["second"]
            assert str(fields[0].V) == "second"
            assert fields[0].objgen == pdf.pages[0].obj.Annots[0].objgen
    finally:
        os.unlink(dest)
