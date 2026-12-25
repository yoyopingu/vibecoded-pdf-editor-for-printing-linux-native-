"""
The slim scrollbar shared by the three document views.
"""
from PyQt6.QtCore import Qt, QPoint
from PyQt6.QtWidgets import QScrollArea, QStyle, QStyleOptionSlider
from PyQt6.QtTest import QTest

from tests.support import FX, _app, _open_single_view, _settle
from tools.viewer.scrollbar import SLIM_W, SlimScrollBar
from tools.preview_status import PreviewStatusBar
from tools.viewer.navigation import DocumentNavigation


def test_document_track_scales_when_pixel_range_exceeds_qt_integer_limit():
    from tools.viewer.viewport import document_track_position, sync_document_track

    bar = SlimScrollBar(Qt.Orientation.Vertical)
    try:
        pages, view_h, max_scroll = 50000, 1000, 50000
        slot = sync_document_track(bar, 25000, pages, view_h, max_scroll, 1234)
        assert bar.maximum() <= 2 ** 31 - 1
        page, offset = document_track_position(bar, bar.value(), slot, pages, view_h)
        assert page == 25000 and abs(offset - 1234) < bar._document_track_factor
        page, offset = document_track_position(bar, bar.maximum(), slot, pages, view_h)
        assert page == pages - 1 and offset == max_scroll

        slot = sync_document_track(bar, 1, pages, view_h, 50001, 0)
        page, offset = document_track_position(bar, bar.value(), slot, pages, view_h)
        assert page == 1 and offset < bar._document_track_factor

        # Returning to a small document must restore exact pixel coordinates.
        slot = sync_document_track(bar, 1, 3, view_h, 100, 25)
        assert bar._document_track_factor == 1
        assert document_track_position(bar, bar.value(), slot, 3, view_h) == (1, 25)
    finally:
        bar.deleteLater()
        _app.processEvents()


def test_preview_status_treats_document_name_as_plain_text():
    status = PreviewStatusBar()
    try:
        status._update_file('/tmp/<b>customer & order.pdf')
        assert status.file_label.textFormat() == Qt.TextFormat.PlainText
        assert status.file_label.text() == '<b>customer & order.pdf'
        assert status.file_label.toolTip() == '<qt>&lt;b&gt;customer &amp; order.pdf</qt>'
    finally:
        status.deleteLater()
        _app.processEvents()


def test_scroll_arrows_do_not_overlap_the_draggable_thumb():
    for orientation in (Qt.Orientation.Vertical, Qt.Orientation.Horizontal):
        bar = SlimScrollBar(orientation)
        bar.resize(SLIM_W, 300) if orientation == Qt.Orientation.Vertical else bar.resize(300, SLIM_W)
        bar.setRange(0, 100)
        bar.setPageStep(20)
        bar.show()
        try:
            _app.processEvents()
            for value in (0, 100):
                bar.setValue(value)
                opt = QStyleOptionSlider()
                bar.initStyleOption(opt)
                rects = [bar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar,
                         opt, part, bar) for part in
                         (QStyle.SubControl.SC_ScrollBarSubLine,
                          QStyle.SubControl.SC_ScrollBarAddLine,
                          QStyle.SubControl.SC_ScrollBarSlider)]
                sub, add, thumb = rects
                assert not sub.intersects(thumb) and not add.intersects(thumb)
                target = add if value == 0 else sub
                QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=target.center())
                assert bar.value() == (1 if value == 0 else 99)
            bar.setValue(0)
            opt = QStyleOptionSlider()
            bar.initStyleOption(opt)
            thumb = bar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar,
                     opt, QStyle.SubControl.SC_ScrollBarSlider, bar)
            QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=thumb.center())
            destination = (QPoint(thumb.center().x(), thumb.center().y() + 90)
                           if orientation == Qt.Orientation.Vertical else
                           QPoint(thumb.center().x() + 90, thumb.center().y()))
            QTest.mouseMove(bar, destination)
            QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=destination)
            assert bar.value() > 0, "the thumb cannot be grabbed and dragged"
        finally:
            bar.close()
            bar.deleteLater()
            _app.processEvents()


def _bar(area):
    bar = area.verticalScrollBar()
    assert isinstance(bar, SlimScrollBar), type(bar).__name__
    assert bar.width() == SLIM_W, bar.width()
    assert area.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOn
    assert bar.isVisible(), "the scrollbar is not showing"
    assert isinstance(area.horizontalScrollBar(), SlimScrollBar)
    return bar


def test_the_three_views_use_one_scrollbar():
    """Single page, page manager and merge scroll with the same 17 px bar.

    The single-page view used to have no bar: a zoomed page could only be
    wheeled. Dragging this one moves the page."""
    from tools.viewer.merge import MergeOrderWidget
    from tools.viewer.panel import PageViewerPanel

    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        assert isinstance(sv._vbar, SlimScrollBar)
        assert isinstance(sv._info_bar, PreviewStatusBar)
        assert sv._vbar.width() == SLIM_W
        # A fitted page still has the bar. Hiding it until the user zoomed
        # is why opening a document showed nothing on the right.
        n = len(sv.model.order)
        assert sv._vbar.isVisible(), "the scrollbar is not on the page"
        assert n >= 2 and sv._vbar.maximum() >= sv._view.height(), \
            f"the bar does not span the document (max {sv._vbar.maximum()})"
        sv._vbar.setValue(sv._vbar.maximum())
        assert _settle(vp, lambda: sv._current == n - 1), \
            f"dragging to the end stayed on page {sv._current + 1}"
        sv._vbar.setValue(0)
        assert _settle(vp, lambda: sv._current == 0), "dragging back did not return to page 1"
        sv._zoom = 4.0
        sv._render()
        assert _settle(vp, lambda: sv._v_slot > sv._view.height() + 20), \
            "zoomed page did not lengthen the bar"
        sv._vbar.setValue(40)
        _app.processEvents()
        assert sv._current == 0 and abs(sv._scroll_y - 40) < 2, \
            f"page {sv._current} scroll {sv._scroll_y}"
    finally:
        vp.deleteLater(); _app.processEvents()

    host = PageViewerPanel(); host.resize(1000, 700); host.show()
    host.open_file(FX["normal"])
    _settle(host, lambda: host.tabs.count(), tries=100)
    host._toggle_manage()
    _settle(host, lambda: host.tabs.currentWidget().in_manage_mode(), tries=80)
    grid_scroll = host.tabs.currentWidget()._manage_widget
    assert isinstance(grid_scroll, QScrollArea)
    _bar(grid_scroll)
    assert isinstance(host.tabs.currentWidget()._manage_status, PreviewStatusBar)
    assert host.tabs.currentWidget()._manage_status.isVisible()
    tab = host.tabs.currentWidget()
    tab.model.select(0)
    tab._manage_panel.grid.selection_changed.emit()
    assert "1" in tab._manage_count.text()
    host.deleteLater(); _app.processEvents()

    mw = MergeOrderWidget([FX["normal"], FX["single"], FX["framed"]])
    mw.resize(1000, 700); mw.show()
    _app.processEvents()
    _bar(mw._scroll)
    assert isinstance(mw._preview_status, PreviewStatusBar)
    assert mw._preview_status.isVisible()
    mw._grid._selected = {0}
    mw._grid.selection_changed.emit(0)
    assert "1" in mw._preview_count.text()
    mw.deleteLater(); _app.processEvents()
    return "17 px bar on the single page, the page grid and the merge grid"


def test_tool_previews_share_the_document_scrollbar_and_status_strip():
    from tests.support import _nup_panel
    from tools.panels.crop_resize import CropResizePanel
    from tools.panels.grayscale import GrayscalePanel

    panels = (_nup_panel(), CropResizePanel(), GrayscalePanel())
    try:
        nup, crop, grey = panels
        for panel, bar in ((nup, nup._page_bar), (crop, crop._page_bar)):
            assert isinstance(bar, SlimScrollBar), type(bar).__name__
            assert bar.width() == SLIM_W
            assert isinstance(panel._pane.navigation, DocumentNavigation)
            assert isinstance(panel._pane.status, PreviewStatusBar)
        nup._set_sheet_range(3)
        nup._pane.navigation.next.click()
        assert nup._page_bar.value() == 1
        assert nup._pane.navigation.page.text() == "2"
        nup._pane.navigation.zoom_in.click()
        assert nup._pane.zoom > 1
        crop._set_page_range(list(range(3)), 3)
        crop._pane.navigation.next.click()
        assert crop._page_bar.value() == 1
        assert isinstance(grey._gs_statusbar, PreviewStatusBar)
        assert isinstance(grey._grid_navigation, DocumentNavigation)
        assert isinstance(grey._preview_scroll.verticalScrollBar(), SlimScrollBar)
        grey.resize(1400, 800)
        grey.show()
        _app.processEvents()
        grey._build_preview(5)
        _app.processEvents()
        grey._grid_navigation.zoom_in.click()
        _app.processEvents()
        assert grey._card_w > grey._card_base_w
        first = grey._preview_cards[0][0]
        next_row = grey._preview_cards[grey._preview_cols][0]
        assert next_row.y() >= first.y() + first.height(), \
            "the grid compressed its cards into overlapping rows"
        assert grey._preview_scroll.verticalScrollBar().maximum() > 0
    finally:
        for panel in panels:
            panel.deleteLater()
        _app.processEvents()
