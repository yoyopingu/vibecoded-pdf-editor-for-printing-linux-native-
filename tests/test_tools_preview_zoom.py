"""Layout's preview zooms, pans and sharpens the way the page view does."""
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtTest import QTest

from tests.support import _app, _open, _spin, _wait_for, FX
from tools.panels.crop_resize import CropResizePanel
from tools.render.images import MAX_RENDER_PX


def test_layout_guides_and_clear_history_are_scoped_to_the_document():
    from tools.panels._shared import PreviewPane

    pane = PreviewPane(lambda *_: (None, ''), rulers=True,
                       guide_page=lambda: ('shared-source.pdf', 0, 0))
    document = ['first.pdf']
    pane._document_key = lambda: document[0]
    try:
        def add_guides():
            page_store, page_key = pane._guide_set(False)
            document_store, document_key = pane._guide_set(True)
            pane._edit_guides(lambda: (
                page_store.setdefault(page_key, {'h': [], 'v': []})['h'].append(10),
                document_store.setdefault(document_key, {'h': [], 'v': []})['v'].append(20)))

        add_guides()
        first_page = pane._guide_key()
        document[0] = 'second.pdf'
        assert pane._guide_key() != first_page
        add_guides()
        second_page = pane._guide_key()
        second_history = pane._guide_stack().index()

        document[0] = 'first.pdf'
        pane._clear_guides(everywhere=True)
        assert first_page not in pane._guides and 'first.pdf' not in pane._pinned
        assert second_page in pane._guides and 'second.pdf' in pane._pinned
        pane.history()
        assert first_page in pane._guides and 'first.pdf' in pane._pinned
        document[0] = 'second.pdf'
        assert pane._guide_stack().index() == second_history
        pane.history()
        assert second_page not in pane._guides and 'second.pdf' not in pane._pinned
        assert first_page in pane._guides and 'first.pdf' in pane._pinned
    finally:
        pane.close()
        pane.deleteLater()
        _app.processEvents()


def _wheel(pane, delta, modifiers=Qt.KeyboardModifier.NoModifier, point=None):
    point = QPointF(point or pane.label.rect().center())
    _app.sendEvent(pane.label, QWheelEvent(
        point, QPointF(pane.label.mapToGlobal(point.toPoint())), QPoint(), QPoint(0, delta),
        Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False))


def test_zoom_keeps_the_pointed_at_spot_and_sharpens_what_is_on_screen():
    _open(FX["normal"])
    panel = CropResizePanel()
    panel.resize(1100, 800)
    try:
        panel.show()
        pane = panel._pane
        assert _wait_for(lambda: pane.label.pixmap().width() > 1)
        _spin(20)
        point = QPointF(pane.label.width() * .5, pane.label.height() * .25)

        def fraction():
            _, y = pane._sheet_origin(*pane._sheet_px)
            return (point.y() - y) / pane._sheet_px[1]

        before = fraction()
        for _ in range(12):
            _wheel(pane, 120, Qt.KeyboardModifier.ControlModifier, point)
        assert abs(fraction() - before) < .01, (before, fraction())
        assert pane._hbar.isVisibleTo(pane) and not panel._page_bar.isVisibleTo(pane)
        assert _wait_for(lambda: pane._details and all(
            image is not None for _, image in pane._details.values()))

        top = pane._scroll_y
        _wheel(pane, -120)
        assert pane._scroll_y > top
        left = pane._scroll_x
        _wheel(pane, -120, Qt.KeyboardModifier.ShiftModifier)
        assert pane._scroll_x > left

        pane._set_zoom(20)
        assert max(pane._sheet_px) > MAX_RENDER_PX
        shown = pane.label.pixmap()
        assert max(shown.width(), shown.height()) < MAX_RENDER_PX
        pane._set_scroll(*pane._sheet_px)
        assert pane._window_covers()

        pane.zoom_fit()
        assert not pane._hbar.isVisibleTo(pane) and not pane._details
    finally:
        panel.close()
        panel.deleteLater()
        _app.processEvents()


def test_one_track_turns_pages_and_shift_dragged_guides_stay_on_every_page():
    _open(FX["normal"])
    panel = CropResizePanel()
    panel.resize(1100, 800)
    try:
        panel.apply_all.setChecked(True)
        panel.show()
        pane = panel._pane
        assert _wait_for(lambda: pane.label.pixmap().width() > 1)
        _spin(20)
        left, top, scale = pane._sheet_on_screen()
        # A real drag out of the top ruler, ending 40 points down the sheet.
        start = QPoint(100, 5)
        end = QPoint(100, int(top + 40 * scale) + pane._ruler_top.height())
        shift = Qt.KeyboardModifier.ShiftModifier
        # Without Shift the line belongs to the page it was drawn on.
        QTest.mousePress(pane._ruler_top, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseRelease(pane._ruler_top, Qt.MouseButton.LeftButton, pos=end)
        assert len(pane.label._guides_h) == 1 and not pane.label._pinned_h
        first = panel._page_bar.value()
        panel._page_bar.setValue(first + 1)
        assert _wait_for(lambda: not pane.label._guides_h)
        panel._page_bar.setValue(first)
        assert _wait_for(lambda: len(pane.label._guides_h) == 1)
        pane._clear_guides(everywhere=False)
        _spin(20)
        left, top, scale = pane._sheet_on_screen()

        QTest.mousePress(pane._ruler_top, Qt.MouseButton.LeftButton, shift, start)
        QTest.mouseRelease(pane._ruler_top, Qt.MouseButton.LeftButton, shift, end)
        assert len(pane.label._pinned_h) == 1 and not pane.label._guides_h
        [placed] = pane._pinned[pane._document_key()]["h"]
        assert abs(placed - 40) < 2

        pane._vbar.setValue(pane._vbar.maximum())
        assert panel._page_bar.value() == panel._page_bar.maximum() > 0
        # Lines return as soon as the new page's size is known.
        assert _wait_for(lambda: len(pane.label._pinned_h) == 1)
        _spin(20)

        # Zoomed, the line stays as far down the sheet, and the same track pans.
        pane._set_zoom(3)
        left, top, scale = pane._sheet_on_screen()
        assert abs(pane.label._pinned_h[0] - (top + placed * scale)) < 2
        page = panel._page_bar.value()
        pane._vbar.setValue(page * pane._v_slot + 30)
        assert panel._page_bar.value() == page and abs(pane._scroll_y - 30) < 1

        # Dragging it back off the sheet removes it.
        pane.zoom_fit()
        at = QPoint(50, int(pane.label._pinned_h[0]))
        QTest.mousePress(pane.label, Qt.MouseButton.LeftButton, pos=at)
        QTest.mouseMove(pane.label, QPoint(50, 0))
        QTest.mouseRelease(pane.label, Qt.MouseButton.LeftButton, pos=QPoint(50, 0))
        assert not pane.label._pinned_h
        pane.history()                  # brings the dragged-off line back
        assert len(pane.label._pinned_h) == 1
        pane.history(redo=True)
        assert not pane.label._pinned_h
    finally:
        panel.close()
        panel.deleteLater()
        _app.processEvents()
