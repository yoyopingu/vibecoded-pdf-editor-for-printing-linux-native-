"""The viewer's quick-crop icon cuts the page it is showing."""
import os

import pikepdf
import pypdfium2 as pdfium
from pypdf import PdfReader
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtTest import QTest

from tests.support import FX, _TMP, _app, _open_single_view, _settle, _wait_for


def _point(sheet, fx, fy):
    return QPoint(round(sheet.left() + fx * sheet.width()),
                  round(sheet.top() + fy * sheet.height()))


def _close(viewer):
    viewer.close()
    viewer.deleteLater()
    _app.processEvents()


def test_quick_crop_sources_are_private_and_cleaned_at_process_exit():
    import subprocess
    import sys

    script = """
import os, sys
from tools.pagebox import crop_page_file
path = crop_page_file(sys.argv[1], 0, 0, (.2, .2, .8, .8))
assert os.path.isfile(path)
if os.name == 'posix':
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(os.path.dirname(path)).st_mode & 0o777 == 0o700
print(path)
"""
    result = subprocess.run([sys.executable, "-c", script, FX["normal"]],
                            capture_output=True, text=True, timeout=30, check=True)
    path = result.stdout.strip()
    assert path and not os.path.exists(path)
    assert not os.path.exists(os.path.dirname(path))


def test_invalid_quick_crop_closes_its_writer():
    from unittest.mock import patch
    from pypdf import PdfWriter
    from tools.pagebox import crop_page_file

    original_close = PdfWriter.close
    closed = []
    def close(writer):
        closed.append(writer)
        original_close(writer)

    with patch.object(PdfWriter, 'close', close):
        try:
            crop_page_file(FX['normal'], 0, 0, (.5, .5, .5, .5))
        except ValueError:
            pass
        else:
            raise AssertionError('zero-size crop was accepted')
    assert len(closed) == 1


def test_quick_crop_icon_cuts_the_current_page_and_saves_it():
    vp, sv = _open_single_view(FX["normal"])
    try:
        tab = vp.tabs.currentWidget()
        model = tab.model
        uid = model.order[sv._current]
        assert uid not in model.foreign_src
        sheet = sv._view._sheet_rect()
        assert sheet is not None
        sv._navigation.crop.setChecked(True)
        assert sv._view._crop_mode and sv._navigation.crop.isChecked()
        QTest.mousePress(sv._view, Qt.MouseButton.LeftButton,
                         pos=_point(sheet, .2, .2))
        QTest.mouseMove(sv._view, _point(sheet, .8, .8))
        assert sv._view._crop_start is not None
        asked = []
        sv._ask_quick_crop_scope = lambda: asked.append(True) or False
        QTest.mouseRelease(sv._view, Qt.MouseButton.LeftButton,
                           pos=_point(sheet, .8, .8))
        assert asked == [True]
        assert not sv._navigation.crop.isChecked()
        assert _wait_for(lambda: uid in model.foreign_src)
        temp, orig = model.foreign_src[uid]
        assert orig == 0 and os.path.exists(temp)
        source = PdfReader(FX["normal"]).pages[0].mediabox
        with pikepdf.open(temp) as pdf:
            box = [float(v) for v in pdf.pages[0].cropbox]
        assert abs(box[0] / float(source.width) - .2) < .04
        assert abs(box[2] / float(source.width) - .8) < .04

        out = os.path.join(_TMP, "quick_crop_saved.pdf")
        tab.save_to(out)
        doc = pdfium.PdfDocument(out)
        w, h = doc[0].get_width(), doc[0].get_height()
        doc.close()
        src = pdfium.PdfDocument(FX["normal"])
        sw, sh = src[0].get_width(), src[0].get_height()
        src.close()
        assert abs(w - sw * .6) < max(5, sw * .03)
        assert abs(h - sh * .6) < max(5, sh * .03)

        # Ctrl+Z in the viewer reverses the quick crop.
        sv._view.setFocus()
        _app.processEvents()
        QTest.keyClick(sv._view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert uid not in model.foreign_src
        assert sv._quick_crop_undo.canRedo()
        QTest.keyClick(sv._view, Qt.Key.Key_Y, Qt.KeyboardModifier.ControlModifier)
        assert uid in model.foreign_src
        _settle(vp, lambda: sv._render_task is None
                and not getattr(sv, "_showing_provisional", False))
    finally:
        _close(vp)


def test_quick_crop_dialog_cancels_and_applies_to_all_pages():
    from tools.viewer.single_page import _QuickCropDialog
    dlg = _QuickCropDialog()
    try:
        assert not dlg.all_pages.isChecked()
        assert dlg.ok_btn.text() and dlg.cancel_btn.text()
    finally:
        dlg.deleteLater()
        _app.processEvents()

    vp, sv = _open_single_view(FX["normal"])
    try:
        tab = vp.tabs.currentWidget()
        model = tab.model
        uids = list(model.order)
        sheet = sv._view._sheet_rect()
        sv._navigation.crop.setChecked(True)
        sv._ask_quick_crop_scope = lambda: None          # Cancel
        QTest.mousePress(sv._view, Qt.MouseButton.LeftButton,
                         pos=_point(sheet, .2, .2))
        QTest.mouseMove(sv._view, _point(sheet, .8, .8))
        QTest.mouseRelease(sv._view, Qt.MouseButton.LeftButton,
                           pos=_point(sheet, .8, .8))
        assert not any(uid in model.foreign_src for uid in uids)

        sv._navigation.crop.setChecked(True)
        sv._ask_quick_crop_scope = lambda: True          # all pages
        QTest.mousePress(sv._view, Qt.MouseButton.LeftButton,
                         pos=_point(sheet, .2, .2))
        QTest.mouseMove(sv._view, _point(sheet, .8, .8))
        QTest.mouseRelease(sv._view, Qt.MouseButton.LeftButton,
                           pos=_point(sheet, .8, .8))
        assert _wait_for(lambda: all(uid in model.foreign_src for uid in uids))

        # One undo step reverts every page of the batch.
        sv._view.setFocus()
        _app.processEvents()
        QTest.keyClick(sv._view, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert not any(uid in model.foreign_src for uid in uids)
        _settle(vp, lambda: sv._render_task is None
                and not getattr(sv, "_showing_provisional", False))
    finally:
        _close(vp)
