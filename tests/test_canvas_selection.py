"""The viewer's hover and selection use the displayed text geometry."""
from PyQt6.QtCore import QPoint, Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtTest import QTest

from tests.support import _app
from tools.viewer.canvas import PdfPageCanvas


def test_text_cursor_tracks_glyphs_and_preserves_crop_and_guide_cursors():
    canvas = PdfPageCanvas()
    canvas.resize(240, 190)
    canvas.show()
    try:
        page = QPixmap(160, 140)
        page.fill(Qt.GlobalColor.white)
        canvas.set_page(page, [("A", 60, 55, 75, 69)], 30, 25)
        _app.processEvents()

        def hover(x, y, shape):
            QTest.mouseMove(canvas, QPoint(x, y))
            assert canvas.cursor().shape() == shape

        hover(64, 60, Qt.CursorShape.IBeamCursor)
        hover(79, 60, Qt.CursorShape.ArrowCursor)
        hover(10, 60, Qt.CursorShape.ArrowCursor)
        canvas.set_guides([60], [])
        hover(64, 60, Qt.CursorShape.SplitVCursor)
        canvas.set_crop_mode(True)
        hover(81, 80, Qt.CursorShape.CrossCursor)
        canvas.set_crop_mode(False)
        hover(64, 59, Qt.CursorShape.SplitVCursor)
        canvas.set_guides([], [])
        hover(64, 60, Qt.CursorShape.IBeamCursor)
        canvas.show_placeholder(30, 25, 160, 140, 0)
        assert canvas.cursor().shape() == Qt.CursorShape.ArrowCursor
    finally:
        canvas.close()
        canvas.deleteLater()
        _app.processEvents()


def test_selection_paints_continuous_stripes_without_filling_between_lines():
    canvas = PdfPageCanvas()
    canvas.resize(180, 160)
    canvas.show()
    try:
        page = QPixmap(180, 160)
        page.fill(Qt.GlobalColor.white)
        canvas.set_page(page, [
            ("A", 40, 35, 50, 50), (" ", 0, 0, 0, 0),
            ("b", 124, 38, 133, 50), ("\n", 0, 0, 0, 0),
            ("C", 40, 65, 50, 79), ("d", 55, 65, 64, 79),
        ], 0, 0)
        _app.processEvents()
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, pos=QPoint(43, 42))
        QTest.mouseMove(canvas, QPoint(72, 71))
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, pos=QPoint(72, 71))
        assert canvas._selected_text() == "A b\nCd"
        image = canvas.grab().toImage()
        stripe = image.pixelColor(43, 42)
        white = image.pixelColor(30, 42)
        assert stripe != white
        assert image.pixelColor(85, 42) == stripe
        assert image.pixelColor(128, 36) == stripe
        assert image.pixelColor(52, 72) == stripe
        assert image.pixelColor(51, 57) == white
        assert image.pixelColor(137, 42) == white
    finally:
        canvas.close()
        canvas.deleteLater()
        _app.processEvents()


def test_double_click_uses_glyph_indices_and_respects_crop_mode():
    canvas = PdfPageCanvas()
    canvas.resize(180, 100)
    canvas.show()
    try:
        page = QPixmap(180, 100)
        page.fill(Qt.GlobalColor.white)
        canvas.set_page(page, [
            ('fi', 10, 20, 25, 40), ('x', 30, 20, 40, 40),
            (' ', 0, 0, 0, 0), ('y', 60, 20, 70, 40),
        ], 0, 0)
        QTest.mouseDClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(65, 30))
        assert canvas._selected_text() == 'y'
        canvas.set_crop_mode(True)
        QTest.mouseDClick(canvas, Qt.MouseButton.LeftButton, pos=QPoint(15, 30))
        assert canvas._selected_text() == 'y'
    finally:
        canvas.close()
        canvas.deleteLater()
        _app.processEvents()
