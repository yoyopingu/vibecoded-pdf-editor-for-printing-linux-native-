"""Exercise the pen through a click and check that the change survives PDF save."""
import os
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QInputDialog
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

from tests.support import _TMP, _app, _open_single_view, _settle
from tools.jobs import Job
from tools.pdf_text import run_text_edit


def test_pen_edits_the_displayed_copy_and_saves_it_with_its_form():
    root = Path(_TMP)
    art = root / "text_background.png"
    Image.new("RGB", (40, 20), "yellow").save(art)
    source = root / "text_original.pdf"
    canvas = Canvas(str(source), pagesize=(300, 240))
    canvas.drawImage(str(art), 10, 160, 140, 50)
    canvas.setFont("Helvetica-Bold", 18)
    canvas.drawString(40, 180, "Muller")
    canvas.drawString(167, 180, "Keep me")
    canvas.acroForm.textfield(name="note", value="editable", x=40, y=40)
    canvas.showPage()
    canvas.save()
    cropped = root / "text_rotated.pdf"
    writer = PdfWriter(clone_from=str(source))
    page = writer.pages[0]
    page.cropbox.lower_left = (10, 15)
    page.cropbox.upper_right = (280, 225)
    page.rotate(90)
    writer.write(cropped)

    viewer, single = _open_single_view(str(cropped))
    try:
        tab = viewer.tabs.currentWidget()
        model = tab.model
        original_uid = model.order[0]
        model.selected = {original_uid}
        [uid] = model.copy_selected()
        model.order.append(uid)
        model.selected = {uid}
        model.rotate_selected(90)
        single.go_to(2)
        assert _settle(viewer, lambda: single._stand_in_is_current() and single._render_task is None)
        sheet = single._view._sheet_rect()
        # CropBox plus two clockwise quarter-turns. The centre of the M is
        # around (46, 187) in the source PDF's bottom-left coordinate system.
        fx, fy = (280 - 46) / 270, (187 - 15) / 210
        hit = QPoint(round(sheet.left() + fx * sheet.width()),
                     round(sheet.top() + fy * sheet.height()))
        with patch.object(QInputDialog, "getText", return_value=("Müller", True)) as dialog:
            QTest.mouseClick(single._navigation.pen, Qt.MouseButton.LeftButton)
            QTest.mouseClick(single._view, Qt.MouseButton.LeftButton, pos=hit)
            assert _settle(viewer, lambda: single._text_job is None)
        assert uid in model.foreign_src, single._text_status.text()
        assert dialog.call_args.kwargs["text"] == "Muller"
        assert original_uid not in model.foreign_src
        page_path, _ = model.foreign_src[uid]
        assert PdfReader(page_path).pages[0].images

        single._view.setFocus()
        QTest.keyClick(single._view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert uid not in model.foreign_src
        QTest.keyClick(single._view, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        assert model.foreign_src[uid] == (page_path, 0)

        assert _settle(viewer, single._stand_in_is_current)
        single._zoom = 12
        width, height = single._page_px(single._display_scale(single._zoom))
        single._scroll_x = fx * width - single._view.width() / 2
        single._scroll_y = fy * height - single._view.height() / 2
        single._render()
        assert _settle(viewer, lambda: single._region_img is not None
                       and single._region_task is None)
        sheet = single._view._sheet_rect()
        hit = QPoint(round(sheet.left() + fx * sheet.width()),
                     round(sheet.top() + fy * sheet.height()))
        with patch.object(QInputDialog, "getText", return_value=("", False)) as dialog:
            QTest.mouseClick(single._view, Qt.MouseButton.LeftButton, pos=hit)
            assert _settle(viewer, lambda: single._text_job is None)
        assert dialog.call_args.kwargs["text"] == "Müller"
        QTest.keyClick(single._view, Qt.Key.Key_Escape)
        assert not single._navigation.pen.isChecked()

        saved = root / "text_saved.pdf"
        tab.save_to(str(saved))
        with PdfReader(saved) as pdf:
            assert "Muller" in pdf.pages[0].extract_text()
            assert "Muller" not in pdf.pages[1].extract_text()
            assert "Müller" in pdf.pages[1].extract_text()
            assert "Keep me" in pdf.pages[1].extract_text()
            assert pdf.pages[1].rotation == 180
            assert tuple(pdf.pages[1].cropbox) == (10, 15, 280, 225)
            assert pdf.get_fields()["note"]["/V"] == "editable"
            assert PdfReader(cropped).pages[0].extract_text().startswith("Muller")
    finally:
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()


def test_edit_can_delete_a_run_and_rejects_text_that_does_not_fit():
    source = os.path.join(_TMP, "text_delete.pdf")
    canvas = Canvas(source, pagesize=(250, 150))
    canvas.setFont("Helvetica", 14)
    canvas.drawString(20, 100, "Remove me")
    canvas.drawString(20, 70, "Keep me")
    canvas.showPage()
    canvas.save()
    job = Job(lambda _job: None)
    args = job, (source, 0, 0), (25 / 250, 45 / 150)
    assert run_text_edit(*args) == {"status": "found", "text": "Remove me"}
    result = run_text_edit(*args, "Too long " * 20, "Remove me")
    assert result == {"status": "too-long"}
    result = run_text_edit(*args, "", "Remove me")
    assert result["status"] == "edited"
    with result["pending"] as directory:
        assert PdfReader(Path(directory) / "page.pdf").pages[0].extract_text().strip() == "Keep me"
