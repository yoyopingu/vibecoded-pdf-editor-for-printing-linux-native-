"""Printing: the wheel walks the preview, the settings pane ignores it.

The dialog's two halves took opposite wheel gestures, and neither was
wired: the pane scrolled whenever the wheel passed over it — sliding the
controls out from under the cursor while the operator was reaching for
the preview — and the preview ignored the wheel entirely, even though
it was the part of the dialog watched while a job was set up. The pane
is a plain QScrollArea subclass that swallows the gesture; the preview
flips pages on it, the way its arrows already do. The Größe/Poster/
Mehrere/Broschüre tab strip is a third consumer: QTabBar switches the
current tab on the wheel by itself, so it gets a subclass that swallows
the gesture too — the tabs stay clickable.
"""
from PyQt6.QtCore import Qt, QPoint, QPointF
from PyQt6.QtGui import QWheelEvent
from PyQt6.QtWidgets import QScrollArea, QWidget
from tests.support import _app, _dispose
from tests.printing_support import _print_tab


def _wheel(widget, dy):
    """Send one wheel notch, the way a mouse sends them."""
    pos = QPointF(widget.width() / 2, widget.height() / 2)
    ev = QWheelEvent(pos, pos, QPoint(0, 0), QPoint(0, dy),
                     Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                     Qt.ScrollPhase.ScrollUpdate, False)
    _app.sendEvent(widget, ev)
    _app.processEvents()


def _tall_scroll(cls):
    """A scroll area whose content is taller than its viewport, so the
    scroll range is real and the wheel has somewhere to go."""
    s = cls()
    s.setWidgetResizable(False)
    inner = QWidget()
    inner.setFixedSize(200, 1000)
    s.setWidget(inner)
    s.resize(300, 300)
    s.show()
    _app.processEvents()
    return s


def test_the_preview_wheel_walks_the_pages_like_the_arrows():
    from tools.printing.preview import _PrintPreview

    tab = _print_tab(6, "wheel_preview.pdf")
    pv = _PrintPreview(tab.pdf_path, tab.model, None)
    try:
        assert pv._current == 0
        _wheel(pv, -120)                       # wheel down = next
        assert pv._current == 1, f"wheel down did not advance: {pv._current}"
        _wheel(pv, -120)
        assert pv._current == 2, pv._current
        _wheel(pv, 120)                        # wheel up = previous
        assert pv._current == 1, pv._current
        # Clamped at the ends, exactly like the arrows' disabled state.
        for _ in range(3):
            _wheel(pv, 120)
        assert pv._current == 0, pv._current
        for _ in range(pv._nav_count()):
            _wheel(pv, -120)
        assert pv._current == pv._nav_count() - 1, (pv._current, pv._nav_count())
    finally:
        _dispose(pv, tab)
    return "the preview wheel flips pages and clamps at both ends"


def test_the_settings_pane_does_not_scroll_on_the_wheel():
    from tools.printing.dialog import _SettingsScroll

    # The scroll is driven from the viewport (wheel -> viewportEvent ->
    # QScrollArea::wheelEvent), so the event goes there. A plain QScrollArea
    # is the control: it must scroll, proving the fixture produces scrolling
    # and that the subclass — not an inert setup — is what prevents it.
    pane = _tall_scroll(_SettingsScroll)
    control = _tall_scroll(QScrollArea)
    pb, cb = pane.verticalScrollBar(), control.verticalScrollBar()
    assert pb.maximum() > 0, f"no scroll range on _SettingsScroll ({pb.maximum()})"
    assert cb.maximum() > 0, f"no scroll range on the control ({cb.maximum()})"
    pb.setValue(0); cb.setValue(0)          # room to scroll down
    p0, c0 = pb.value(), cb.value()
    _wheel(pane.viewport(), -120)
    _wheel(pane.viewport(), -120)
    _wheel(control.viewport(), -120)
    assert pb.value() == p0, f"pane scrolled on wheel: {p0} -> {pb.value()}"
    assert cb.value() != c0, \
        f"control did not scroll — fixture is inert ({c0} -> {cb.value()})"
    # And the scrollbar itself still moves the pane on a short screen.
    pb.setValue(pb.maximum())
    assert pb.value() == pb.maximum()
    _dispose(pane, control)
    return "the pane stays put on the wheel; the control scrolls; the bar works"


def test_the_handling_tabs_do_not_switch_on_the_wheel():
    from tools.printing.dialog import _HandlingTabs
    from tests.printing_support import _print_dialog

    # A plain QTabBar switches the current tab on the wheel by itself —
    # verified in this Qt version — so the gesture used to jump the
    # dialog between Größe / Poster / Mehrere / Broschüre while the
    # operator was reaching for the preview. The bar now swallows it;
    # clicking a tab still switches.
    tab, dlg = _print_dialog(2, "tabs_wheel.pdf")
    try:
        bar = dlg._handling_bar
        assert isinstance(bar, _HandlingTabs), type(bar)
        assert bar.count() == 4
        before = bar.currentIndex()
        for _ in range(3):
            _wheel(bar, -120)          # wheel down would go to the next tab
        assert bar.currentIndex() == before, \
            f"wheel switched the tab: {before} -> {bar.currentIndex()}"
        for _ in range(3):
            _wheel(bar, 120)
        assert bar.currentIndex() == before, \
            f"wheel switched the tab: {before} -> {bar.currentIndex()}"
        # The tabs are still tabs: clicking one switches the mode.
        bar.setCurrentIndex(3)
        _app.processEvents()
        assert bar.currentIndex() == 3
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()
    return "the handling tabs stay put on the wheel; clicking still switches"


def test_the_dialog_wires_the_settings_pane_to_the_wheel_safe_scroll():
    from tools.printing.dialog import _SettingsScroll
    from tests.printing_support import _print_dialog

    # A real dialog, the way test_the_print_button_is_fully_inside_a_short_
    # dialog builds one: the wiring check belongs with the dialog that owns
    # the pane, and the dialog machinery here does not fault on its own.
    tab, dlg = _print_dialog(2, "wheel_dlg.pdf")
    try:
        sa = dlg.findChild(_SettingsScroll)
        assert sa is not None, "the dialog settings pane is not a _SettingsScroll"
        # The pane attribute is the content widget; the scroll area is its
        # parent. Both have to be the real pair the dialog builds.
        assert sa.widget() is dlg._settings_pane, \
            "the wheel-safe scroll area does not wrap the settings pane"
    finally:
        dlg.close(); tab.deleteLater(); _app.processEvents()
    return "the dialog's settings pane is the wheel-safe scroll area"
