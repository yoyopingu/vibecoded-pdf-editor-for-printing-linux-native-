"""Exercise the pen through a click and check that the change survives PDF save."""
import os
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pikepdf
from PIL import Image
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QMessageBox
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

from tests.support import _TMP, _app, _open_single_view, _settle
from tools.jobs import Job
from tools.pdf_text import keep_edited_page, run_text_edit
from tools.pdf_access import discard_unlocked_copy, unlock_to_temp
from tools.pagebox import write_view_pages


def test_edited_page_provenance_expires_when_either_file_changes():
    import tempfile
    from tools.pagebox import _content_source, register_content_source

    with tempfile.TemporaryDirectory(dir=_TMP) as folder:
        original = os.path.join(folder, 'original.pdf')
        edited = os.path.join(folder, 'edited.pdf')
        for path in (original, edited):
            with open(path, 'wb') as stream:
                stream.write(b'first')
        register_content_source(edited, original, 3)
        assert _content_source(edited) == (original, 3)
        stat = os.stat(original)
        with open(original, 'wb') as stream:
            stream.write(b'other')
        os.utime(original, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert _content_source(edited) is None

        register_content_source(edited, original, 3)
        replacement = os.path.join(folder, 'replacement.pdf')
        with open(replacement, 'wb') as stream:
            stream.write(b'other')
        os.replace(replacement, edited)
        assert _content_source(edited) is None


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
        editor = single._text_editor
        assert not editor.isVisible()
        QTest.mouseClick(single._navigation.pen, Qt.MouseButton.LeftButton)
        assert editor.isVisible() and not editor.input.isVisible()
        assert _settle(viewer, lambda: single._text_job is None)
        assert len(single._text_regions) == 2, editor.status.text()
        assert editor.geometry().right() < single._view.mapTo(single, QPoint()).x()
        assert _settle(viewer, lambda: single._stand_in_is_current() and single._render_task is None)
        sheet = single._view._sheet_rect()
        # CropBox plus two clockwise quarter-turns. The centre of the M is
        # around (46, 187) in the source PDF's bottom-left coordinate system.
        fx, fy = (280 - 46) / 270, (187 - 15) / 210
        hit = QPoint(round(sheet.left() + fx * sheet.width()),
                     round(sheet.top() + fy * sheet.height()))
        QTest.mouseClick(single._view, Qt.MouseButton.LeftButton, pos=hit)
        assert editor.input.isVisible()
        assert editor.input.toPlainText() == "Muller"
        editor.input.setPlainText("Müller")
        single.go_to(1)
        assert single._current == 1 and editor.input.toPlainText() == "Müller"
        QTest.mouseClick(editor.apply, Qt.MouseButton.LeftButton)
        assert _settle(viewer, lambda: single._text_job is None)
        assert uid in model.foreign_src, editor.status.text()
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
        assert _settle(viewer, lambda: single._text_job is None)
        QTest.mouseClick(single._view, Qt.MouseButton.LeftButton, pos=hit)
        assert editor.input.toPlainText() == "Müller" and editor.input.isVisible()
        QTest.keyClick(editor.input, Qt.Key.Key_Escape)
        assert not editor.input.isVisible() and single._navigation.pen.isChecked()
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
    args = job, (source, 0, 0)
    boxes = run_text_edit(*args)["regions"]
    assert [box["text"] for box in boxes] == ["Remove me", "Keep me"]
    result = run_text_edit(*args, 0, "Too long " * 80, "Remove me")
    assert result == {"status": "too-long"}
    result = run_text_edit(*args, 0, "", "Remove me")
    assert result["status"] == "edited"
    with result["pending"] as directory:
        assert PdfReader(Path(directory) / "page.pdf").pages[0].extract_text().strip() == "Keep me"


def test_edit_rejects_mixed_opacity_instead_of_changing_appearance():
    source = os.path.join(_TMP, "text_mixed_opacity.pdf")
    canvas = Canvas(source, pagesize=(300, 180))
    canvas.setFont("Helvetica", 14)
    text = canvas.beginText(20, 120)
    text.textOut("Opaque ")
    canvas.drawText(text)
    canvas.setFillAlpha(.4)
    canvas.drawString(68, 120, "transparent")
    canvas.save()
    job = Job(lambda _job: None)
    args = job, (source, 0, 0)
    regions = run_text_edit(*args)["regions"]
    assert len(regions) == 1, regions
    original = regions[0]["text"]
    assert run_text_edit(*args, 0, original + "!", original) == {"status": "unsupported"}


def test_multiline_unicode_and_font_size_with_hidden_text_and_internal_link():
    source = os.path.join(_TMP, "text_link.pdf")
    canvas = Canvas(source, pagesize=(360, 240))
    canvas.setFont("Helvetica-Bold", 14)
    canvas.drawString(30, 180, "Opening heading goes here")
    canvas.setFont("Helvetica", 14)
    canvas.drawString(30, 163, "The second line stays distinct")
    canvas.linkRect("", "next", (30, 161, 220, 195))
    hidden = canvas.beginText(30, 100)
    hidden.setTextRenderMode(3)
    hidden.textOut("Hidden OCR")
    canvas.drawText(hidden)
    canvas.showPage()
    canvas.bookmarkPage("next")
    canvas.drawString(35, 185, "Link destination")
    canvas.showPage()
    canvas.save()

    job = Job(lambda _job: None)
    args = job, (source, 0, 0)
    regions = run_text_edit(*args)["regions"]
    assert len(regions) == 1, regions
    old = "Opening heading goes here\nThe second line stays distinct"
    assert regions[0]["text"] == old
    new = "Новый заголовок 世界\nThe second line stays distinct"
    result = run_text_edit(*args, 0, new, old, size=12)
    assert result["status"] == "edited"
    edited = keep_edited_page(result["pending"], args[1])
    output = Path(_TMP) / "text_link_saved.pdf"
    with PdfWriter() as writer:
        write_view_pages(writer, [(edited, 0), (source, 1)])
        writer.write(output)
    with PdfReader(output) as reader:
        assert "Новый заголовок" in reader.pages[0].extract_text()
        assert "世界" in reader.pages[0].extract_text()
        assert "The second line stays distinct" in reader.pages[0].extract_text()
        assert "Hidden OCR" in reader.pages[0].extract_text()
        assert reader.pages[0]["/Annots"][0].get_object()["/Dest"][0] == reader.pages[1].indirect_reference
        assert "Link destination" in reader.pages[1].extract_text()
    with pikepdf.open(output) as pdf:
        assert not any(b"Opening heading goes here" in obj.read_bytes()
                       for obj in pdf.objects if isinstance(obj, pikepdf.Stream))
    reloaded = run_text_edit(job, (str(output), 0, 0))["regions"]
    assert reloaded[0]["text"] == new
    assert abs(reloaded[0]["size"] - 12) < .02


def test_sideways_text_keeps_its_direction_and_can_be_edited_again():
    source = os.path.join(_TMP, "text_sideways.pdf")
    canvas = Canvas(source, pagesize=(300, 240))
    canvas.translate(100, 25)
    canvas.rotate(90)
    canvas.setFont("Times-Bold", 15)
    canvas.drawString(0, 0, "Original")
    canvas.save()
    job = Job(lambda _job: None)
    result = run_text_edit(job, (source, 0, 0), 0, "Replacement", "Original")
    assert result["status"] == "edited"
    with result["pending"] as directory:
        path = str(Path(directory) / "page.pdf")
        box = run_text_edit(job, (path, 0, 0))["regions"][0]
        x0, y0, x1, y1 = box["box"]
        assert y1 - y0 > 4 * (x1 - x0)
        edit = run_text_edit(job, (path, 0, 0), 0, "Another edit", "Replacement")
        assert edit["status"] == "edited"
        with edit["pending"] as edited_again:
            text = PdfReader(Path(edited_again) / "page.pdf").pages[0].extract_text().strip()
            assert text == "Another edit"


def test_shaped_text_keeps_its_anchor_and_logical_text_when_reedited():
    source = os.path.join(_TMP, "text_shaping.pdf")
    canvas = Canvas(source, pagesize=(300, 240))
    canvas.setFont("Helvetica", 16)
    canvas.drawString(35, 185, "Replace this")
    canvas.drawString(35, 35, "Leave this")
    canvas.save()
    job = Job(lambda _job: None)

    for replacement in ("नमस्ते दुनिया", "مرحبا بالعالم"):
        result = run_text_edit(job, (source, 0, 0), 0, replacement, "Replace this")
        assert result["status"] == "edited"
        with result["pending"] as directory:
            path = str(Path(directory) / "page.pdf")
            boxes = run_text_edit(job, (path, 0, 0))["regions"]
            index = next(i for i, box in enumerate(boxes) if box["text"] != "Leave this")
            assert boxes[index]["text"] == replacement
            assert abs(boxes[index]["box"][0] * 300 - 35) < .1
            again = run_text_edit(job, (path, 0, 0), index, "Edited again", replacement)
            assert again["status"] == "edited"
            with again["pending"] as updated:
                text = PdfReader(Path(updated) / "page.pdf").pages[0].extract_text()
                assert "Edited again" in text and "Leave this" in text


def test_pen_changes_selected_word_style_and_reopens_saved_fonts():
    source = os.path.join(_TMP, "text_faces.pdf")
    canvas = Canvas(source, pagesize=(300, 180))
    canvas.setFont("Helvetica-BoldOblique", 16)
    canvas.drawString(20, 120, "Some words")
    canvas.save()
    viewer, single = _open_single_view(source)
    try:
        tab = viewer.tabs.currentWidget()
        single._navigation.pen.click()
        assert _settle(viewer, lambda: single._text_job is None)
        single._pick_text(0)
        editor = single._text_editor
        assert editor.family.currentText() == "Helvetica"
        assert editor.bold.isChecked() and editor.italic.isChecked()
        assert not editor.apply.isEnabled()
        cursor = editor.input.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(4, cursor.MoveMode.KeepAnchor)
        editor.input.setTextCursor(cursor)
        QTest.mouseClick(editor.bold, Qt.MouseButton.LeftButton)
        assert not editor.bold.isChecked() and editor.apply.isEnabled()
        QTest.keyClick(editor.input, Qt.Key.Key_I, Qt.KeyboardModifier.ControlModifier)
        assert not editor.italic.isChecked()
        QTest.mouseClick(editor.family, Qt.MouseButton.LeftButton)
        picker = editor.family
        assert picker.popup.isVisible()
        QTest.keyClicks(picker.search, "zzzznoresult")
        assert picker.empty.isVisible() and picker.results.count() == 0
        picker.search.selectAll()
        QTest.keyClicks(picker.search, "courier")
        assert picker.results.item(0).text() == "Courier"
        assert picker.search.geometry().bottom() < picker.results.geometry().top()
        QTest.keyClick(picker.search, Qt.Key.Key_Escape)
        assert not picker.popup.isVisible() and editor.input.isVisible()
        QTest.mouseClick(picker, Qt.MouseButton.LeftButton)
        assert not picker.search.text()
        QTest.keyClicks(picker.search, "courier")
        QTest.keyClick(picker.search, Qt.Key.Key_Return)
        assert not picker.popup.isVisible() and picker.currentText() == "Courier"
        assert editor.has_draft()
        editor.input.selectAll()
        assert editor.family.currentIndex() == -1
        editor.apply.click()
        assert _settle(viewer, lambda: single._text_job is None)
        assert tab.model.foreign_src, editor.status.text()
        saved = os.path.join(_TMP, "text_faces_saved.pdf")
        tab.save_to(saved)
        job = Job(lambda _job: None)
        info = run_text_edit(job, (saved, 0, 0))["regions"][0]
        assert info["runs"] == [["Some", "Courier", False, False],
                                [" words", "Helvetica", True, True]], info
        again = run_text_edit(job, (saved, 0, 0), 0, "Some words", "Some words",
                              formats=[("Some words", 0, "Times", True, True)])
        assert again["status"] == "edited"
        with again["pending"] as directory:
            page = str(Path(directory) / "page.pdf")
            info = run_text_edit(job, (page, 0, 0))["regions"][0]
            assert info["runs"] == [["Some words", "Times", True, True]], info
    finally:
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()


def test_preview_preserves_draft_and_applies_the_staged_color_and_size():
    source = os.path.join(_TMP, "text_review.pdf")
    canvas = Canvas(source, pagesize=(360, 240))
    canvas.setFont("Times-Roman", 14)
    canvas.drawString(32, 180, "Check these words")
    canvas.save()
    viewer, single = _open_single_view(source, w=600, h=620)
    try:
        tab = viewer.tabs.currentWidget()
        single._navigation.pen.click()
        assert _settle(viewer, lambda: single._text_job is None)
        single._pick_text(0)
        editor = single._text_editor
        cursor = editor.input.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(5, cursor.MoveMode.KeepAnchor)
        editor.input.setTextCursor(cursor)
        editor.size.setValue(18)
        editor._change_color(0x009966)
        assert editor.preview.isEnabled()
        viewer._close_tab(0)
        assert viewer.tabs.currentWidget() is tab
        assert editor.input.textCursor().selectedText() == "Check"
        for attempt in range(2):
            editor.preview.click()
            assert _settle(viewer, lambda: single._text_job is None and
                           single._stand_in_is_current() and single._render_task is None)
            assert editor.previewing and not editor.input.isVisible(), editor.status.text()
            assert not tab.model.foreign_src
            assert not single._quick_crop_undo.canUndo()
            preview_path = Path(single._last_pm_key[0])
            assert preview_path != Path(source)
            if attempt == 0:
                QTest.keyClick(single._view, Qt.Key.Key_Escape)
                assert _settle(viewer, single._stand_in_is_current)
                assert not preview_path.exists()
                assert editor.input.textCursor().selectedText() == "Check"
                assert editor.size.value() == 18 and editor.ink == 0x009966
                assert single._last_pm_key[0] == source
        staged = preview_path.read_bytes()
        editor.apply.click()
        assert _settle(viewer, lambda: single._text_job is None)
        path, _ = tab.model.foreign_src[tab.model.order[0]]
        assert Path(path).read_bytes() == staged
        assert single._quick_crop_undo.count() == 1
        assert single.has_unsaved_text()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
            assert not viewer.can_close_text_edits(0)
        single._quick_crop_undo.undo()
        assert not single.has_unsaved_text()
        single._quick_crop_undo.redo()
        assert single.has_unsaved_text()
        output = os.path.join(_TMP, "text_review_saved.pdf")
        tab.save_to(output)
        result = run_text_edit(Job(lambda _job: None), (output, 0, 0))
        region = result["regions"][0]
        assert region["text"] == "Check these words"
        assert region["details"] == [[18, 0x009966], [14, 0]], region
        assert all(run[1] == "Times" for run in region["runs"]), region
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Save):
            assert viewer.can_close_text_edits(0)
        assert not single.has_unsaved_text()
        saved = run_text_edit(Job(lambda _job: None), (source, 0, 0))
        assert saved["regions"][0]["details"] == region["details"]
    finally:
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()


def test_rapid_page_turns_wait_for_the_cancelled_text_scan():
    source = os.path.join(_TMP, "text_scan_queue.pdf")
    canvas = Canvas(source)
    for page in range(1, 6):
        canvas.drawString(30, 500, f"Page {page}")
        canvas.showPage()
    canvas.save()

    viewer, single = _open_single_view(source)
    started = Event()
    release = Event()
    pages = []

    def scan(job, source, *args, **kwargs):
        index = source[1]
        pages.append(index)
        if index == 0:
            started.set()
            assert release.wait(5)
        return run_text_edit(job, source, *args, **kwargs)

    try:
        with patch("tools.viewer.single_page.run_text_edit", side_effect=scan):
            single._navigation.pen.click()
            assert _settle(viewer, started.is_set)
            first = single._text_job
            for page in range(2, 6):
                single.go_to(page)
                _app.processEvents()
                assert single._text_job is first
            assert first.cancelled
            assert pages == [0]

            release.set()
            assert _settle(viewer, lambda: single._text_job is None and single._text_regions)
            assert pages == [0, 4]
            assert [region["text"] for region in single._text_regions] == ["Page 5"]
    finally:
        release.set()
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()


def test_text_scan_keeps_unlocked_source_until_worker_finishes():
    root = Path(_TMP)
    plain = root / "text_lease_plain.pdf"
    encrypted = root / "text_lease_encrypted.pdf"
    canvas = Canvas(str(plain))
    canvas.drawString(30, 500, "Customer text")
    canvas.save()
    with pikepdf.open(plain) as pdf:
        pdf.save(encrypted, encryption=pikepdf.Encryption(user="secret", owner="secret"))
    with patch("tools.pdf_access.unlocked_dir", return_value=str(root)):
        source = unlock_to_temp(str(encrypted), "secret")
    viewer, single = _open_single_view(source)
    started, release = Event(), Event()

    def scan(job, page_source, *args, **kwargs):
        started.set()
        assert release.wait(5)
        assert os.path.exists(page_source[0])
        return run_text_edit(job, page_source, *args, **kwargs)

    try:
        with patch("tools.viewer.single_page.run_text_edit", side_effect=scan):
            single._navigation.pen.click()
            assert _settle(viewer, started.is_set)
            job = single._text_job
            discard_unlocked_copy(source)
            assert os.path.exists(source)
            release.set()
            assert _settle(viewer, lambda: job.is_finished)
            assert not os.path.exists(source)
    finally:
        release.set()
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()
        discard_unlocked_copy(source)


def test_failed_page_box_read_can_be_retried():
    source = os.path.join(_TMP, "page_box_retry.pdf")
    canvas = Canvas(source)
    canvas.drawString(30, 500, "Page")
    canvas.save()
    viewer, single = _open_single_view(source)
    try:
        single._clear_page_boxes()
        with patch("tools.viewer.single_page.read_display_boxes", side_effect=OSError("read failed")):
            single._request_page_boxes(source, 0, 0)
            assert _settle(viewer, lambda: single._box_key is None)
        single._request_page_boxes(source, 0, 0)
        assert _settle(viewer, lambda: single._box_job is None)
        assert single._box_key is not None
        assert single._view._page_boxes is not None
    finally:
        viewer.close()
        viewer.deleteLater()
        _app.processEvents()
