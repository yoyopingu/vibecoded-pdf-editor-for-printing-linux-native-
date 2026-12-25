"""
Rulers and guides.
"""
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeyEvent

from tests.support import FX, _app, _open_single_view, _settle, _spin
from tools.viewer.dimensions import chain, label

MM_PER_PT = 25.4 / 72.0


def _mm(points):
    return [round(p * MM_PER_PT, 1) for p in points]


def _at_mm(sv, axis, millimetres):
    """Where a guide `millimetres` into the sheet lands on screen."""
    ox, oy, px_per_pt = sv._sheet_on_screen()
    origin = oy if axis == "h" else ox
    return origin + millimetres / MM_PER_PT * px_per_pt


def test_ruler_tick_spacing_stays_bounded_for_very_large_sheets():
    from tools.viewer.rulers import RulerBar

    bar = RulerBar()
    try:
        bar.set_scale(0, 0.00001)
        assert bar._step_mm() * bar._px_per_mm >= 6
    finally:
        bar.deleteLater()
        _app.processEvents()


def test_ctrl_r_shows_the_rulers():
    """Acrobat's shortcut, and Acrobat's default: off until asked for.

    The info-bar button is the same switch, and has to show the state even
    when the shortcut was what flipped it — otherwise a pressed-looking button
    turns the rulers *off*."""
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        assert not sv._ruler_top.isVisible(), "the rulers started out on"
        assert not sv._ruler_btn.isChecked()
        press = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_R,
                          Qt.KeyboardModifier.ControlModifier, "r")
        sv.keyPressEvent(press)
        _spin(10)
        assert sv._ruler_top.isVisible() and sv._ruler_left.isVisible(), \
            "Ctrl+R did not show both rulers"
        assert sv._ruler_btn.isChecked(), "the button did not follow the shortcut"

        sv.keyPressEvent(press)
        _spin(10)
        assert not sv._ruler_top.isVisible(), "Ctrl+R did not hide them again"
        assert not sv._ruler_btn.isChecked()

        sv._ruler_btn.click()
        _spin(10)
        assert sv._ruler_top.isVisible(), "the button did not show the rulers"
        sv._ruler_btn.click()
        _spin(10)
        assert not sv._ruler_top.isVisible(), "the button did not hide them"
    finally:
        vp.deleteLater(); _app.processEvents()
    return "off, on, off — by shortcut and by button, staying in step"


def test_a_guide_stays_where_it_was_put_on_the_page():
    """A guide 40 mm into the sheet is 40 mm into the sheet at any zoom.

    That is the whole reason they are kept in page coordinates rather than in
    pixels: a guide marking a margin is useless if zooming moves it off the
    margin."""
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        sv.toggle_rulers(); _spin(10)
        sv._drop_guide("h", _at_mm(sv, "h", 40.0))
        sv._drop_guide("v", _at_mm(sv, "v", 25.0))
        page = sv._guides[sv._current_page_key()]
        assert _mm(page["h"]) == [40.0], _mm(page["h"])
        assert _mm(page["v"]) == [25.0], _mm(page["v"])

        # Where it is drawn must follow the page, not stay put on the glass.
        before_px = sv._view._guides_h[0]
        sv._zoom = 2.5
        sv._render()
        _settle(vp, lambda: sv._render_task is None and sv._region_task is None,
                tries=300)
        _spin(10)
        page = sv._guides[sv._current_page_key()]
        assert _mm(page["h"]) == [40.0], "zooming moved the guide on the page"
        after_px = sv._view._guides_h[0]
        assert abs(after_px - before_px) > 5, \
            "the guide stayed at the same place on screen while the page grew"
    finally:
        vp.deleteLater(); _app.processEvents()
    return "40 mm at 1.0x and at 2.5x, drawn in two different places"


def test_guides_belong_to_the_page_they_were_drawn_on():
    """As in Acrobat, which offers "clear guides on page" separately from
    "clear all guides" precisely because they are per page."""
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        sv.toggle_rulers(); _spin(10)
        sv._drop_guide("h", _at_mm(sv, "h", 30.0))
        first = sv._current_page_key()

        sv.next_page()
        _settle(vp, lambda: sv._render_task is None and sv._region_task is None,
                tries=300)
        _spin(10)
        assert sv._current_page_key() != first
        assert not sv._guides.get(sv._current_page_key(), {"h": []})["h"], \
            "a guide drawn on page 1 turned up on page 2"
        assert sv._view._guides_h == [], "page 2 is drawing page 1's guide"

        sv._drop_guide("h", _at_mm(sv, "h", 60.0))
        sv._clear_guides(everywhere=False)
        assert not sv._guides.get(sv._current_page_key(), {"h": []})["h"]
        assert _mm(sv._guides[first]["h"]) == [30.0], \
            "clearing this page's guides took another page's with it"

        sv._clear_guides(everywhere=True)
        assert not sv._guides, "clear all left something behind"
    finally:
        vp.deleteLater(); _app.processEvents()
    return "per page, and cleared per page"


def test_a_pinned_guide_stays_on_every_page():
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        sv.toggle_rulers(); _spin(10)
        sv._drop_guide("h", _at_mm(sv, "h", 30.0))
        sv._drop_guide("v", _at_mm(sv, "v", 40.0), True)

        sv.next_page()
        _settle(vp, lambda: sv._render_task is None and sv._region_task is None,
                tries=300)
        _spin(10)
        assert sv._view._guides_h == [] and len(sv._view._pinned_v) == 1

        sv._clear_guides(everywhere=False)
        assert len(sv._view._pinned_v) == 1, "clearing a page took a pinned guide"
        sv._clear_guides(everywhere=True)
        assert not sv._pinned and not sv._view._pinned_v
    finally:
        vp.deleteLater(); _app.processEvents()
    return "orange on every page, cyan on its own"


def test_guides_are_undone_and_redone():
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        sv.toggle_rulers(); _spin(10)
        sv._drop_guide("h", _at_mm(sv, "h", 30.0))
        sv._drop_guide("v", _at_mm(sv, "v", 40.0), True)
        sv._guide_moved("v", 0, sv._view._pinned_v[0], True)    # a mere click
        undo = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Z,
                         Qt.KeyboardModifier.ControlModifier, "z")
        sv.keyPressEvent(undo)
        assert not sv._view._pinned_v and len(sv._view._guides_h) == 1
        vp.history()
        assert not sv._view._guides_h
        vp.history(redo=True)
        vp.history(redo=True)
        assert len(sv._view._guides_h) == 1 and len(sv._view._pinned_v) == 1

        sv._clear_guides(everywhere=True)
        vp.history()
        assert len(sv._view._guides_h) == 1 and len(sv._view._pinned_v) == 1
        assert not sv.has_unsaved_text()
    finally:
        vp.deleteLater(); _app.processEvents()
    return "add and clear, undone and redone"


def test_history_arrows_appear_only_when_they_can_do_something():
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    undo, redo = vp._history_btns

    def shown():
        _spin(5)
        if vp._history_box.isHidden():
            return None
        return undo.isEnabled(), redo.isEnabled()

    try:
        sv.toggle_rulers(); _spin(10)
        assert shown() is None
        sv._drop_guide("h", _at_mm(sv, "h", 30.0))
        assert shown() == (True, False)
        undo.click()
        assert shown() == (False, True)
        redo.click()
        assert shown() == (True, False)
        sv.reset_page_edits()
        assert shown() is None
    finally:
        vp.deleteLater(); _app.processEvents()
    return "hidden, then each enabled only when it has work"


def test_distances_run_from_edge_to_edge_through_the_guides():
    mm = 72 / 25.4
    stretches = chain([150 * mm, 50 * mm, 400 * mm], 210 * mm)
    assert [label(b - a) for a, b in stretches] == ["50 mm", "100 mm", "60 mm"]
    assert chain([], 210 * mm) == []
    return "edge, line, line, edge; lines off the sheet ignored"


def test_a_guide_dropped_off_the_sheet_is_not_kept():
    """Letting go outside the page discards it — which is also how an unwanted
    guide is thrown away: drag it back over its ruler."""
    vp, sv = _open_single_view(FX["normal"], 900, 700)
    try:
        sv.toggle_rulers(); _spin(10)
        sv._drop_guide("h", _at_mm(sv, "h", -30.0))     # above the sheet
        sv._drop_guide("v", _at_mm(sv, "v", 9999.0))    # off to the right
        assert not sv._guides.get(sv._current_page_key(), {"h": [], "v": []})["h"]
        assert not sv._guides.get(sv._current_page_key(), {"h": [], "v": []})["v"]

        # One that is kept, then dragged off the sheet again.
        sv._drop_guide("h", _at_mm(sv, "h", 50.0))
        assert len(sv._guides[sv._current_page_key()]["h"]) == 1
        sv._guide_moved("h", 0, _at_mm(sv, "h", -20.0))
        assert not sv._guides[sv._current_page_key()]["h"], \
            "dragging a guide off the sheet did not remove it"
    finally:
        vp.deleteLater(); _app.processEvents()
    return "dropped outside: discarded; dragged outside: removed"


def test_opening_a_file_gives_the_preview_the_keyboard():
    """The arrow keys have to work as soon as a file is open.

    They did not: focus was set from the tab-change handler, which never runs
    for the *first* file — addTab makes the new tab current by itself, so the
    following setCurrentIndex is a no-op and the signal is not emitted. And at
    startup, where a file is opened before the window is shown, focus set on a
    widget that is not on screen yet does not survive. Either way the keys went
    to whatever was focused before, until the preview was clicked.

    Tested by the mechanism rather than the symptom: the offscreen platform
    hands focus to the canvas on its own, so simply opening a file and looking
    proves nothing. Focus is deliberately taken away in the same event-loop
    turn — the deferred claim must win, which is exactly what makes it survive
    a window that is not visible yet.
    """
    from PyQt6.QtWidgets import QApplication, QPushButton
    from tools.viewer.panel import PageViewerPanel

    vp = PageViewerPanel(); vp.resize(900, 700); vp.show()
    try:
        _spin(10)
        vp.open_file(FX["normal"])
        _settle(vp, lambda: vp.tabs.count() and vp.tabs.currentWidget().single._last_pm,
                tries=300)

        # Whatever the platform or the tab widget did with focus, take it away
        # again before the event loop next turns — standing in for a window
        # that had not been shown when the focus was first set.
        elsewhere = [b for b in vp.findChildren(QPushButton) if b.isVisible()]
        assert elsewhere, "no button to park focus on"
        elsewhere[0].setFocus()
        assert not vp.tabs.currentWidget().single._view.hasFocus()

        vp.focus_page_view()
        _spin(20)
        view = vp.tabs.currentWidget().single._view
        assert view.hasFocus(), (
            "the preview did not claim the keyboard; focus is on "
            f"{type(QApplication.focusWidget()).__name__}")

        # And the keys really turn pages, which is what the focus is for.
        single = vp.tabs.currentWidget().single
        before = single._current
        press = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down,
                          Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(QApplication.focusWidget(), press)
        _spin(20)
        assert single._current != before, "Down did not move off the first page"
    finally:
        vp.deleteLater(); _app.processEvents()
    return "the preview claims the keyboard, and Down turns the page"


def test_the_rulers_measure_the_page_that_is_actually_on_screen():
    """Switching the bars on takes 22 px of width and of height away from the
    page, and the page has to be laid out again for the room it has left.

    It was not, so the sheet stayed the size it had been rendered at while the
    rulers measured the size it should have been — 477 px drawn against 461 px
    assumed on a 1100 px window, which is every reading on them 3.4 % out. The
    numbers came right the moment anything else caused a render, so zooming
    once "fixed" the rulers and hid the fault.
    """
    vp, sv = _open_single_view(FX["normal"], 1100, 800)

    def mismatch():
        """How far the ruler's idea of the page is from the page on screen."""
        sheet = sv._sheet_on_screen()
        pm = sv._last_pm
        assert sheet is not None and pm is not None, "nothing measured yet"
        drawn = pm.width()
        assumed = sheet[2] * sv._page_w_pt
        return abs(drawn - assumed) / max(1, drawn)

    _settle(vp, lambda: sv._render_task is None, tries=100)
    assert mismatch() < 0.01, "the fixture is wrong before the rulers are on"

    sv.toggle_rulers()
    _app.processEvents()
    _settle(vp, lambda: sv._render_task is None, tries=200)
    on = mismatch()
    assert on < 0.01, f"rulers on: the page and the scale differ by {on*100:.1f}%"

    # And back off again: the page gets the room returned, same requirement.
    sv.toggle_rulers()
    _app.processEvents()
    _settle(vp, lambda: sv._render_task is None, tries=200)
    off = mismatch()
    assert off < 0.01, f"rulers off: the page and the scale differ by {off*100:.1f}%"
    return "scale matches the sheet with the bars on and off"
