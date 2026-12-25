"""
Zoom, scroll and document-track rules shared by the page view and the output-sheet previews.

One copy, so Ctrl+wheel keeps the same point under the pointer and "100%" means
the same size on screen in the Preview and in Layout.
"""
from PyQt6.QtWidgets import QApplication


MIN_ZOOM = 0.1
MAX_ZOOM = 40.0
_QT_INT_MAX = 2 ** 31 - 1


def clamp_zoom(zoom):
    return max(MIN_ZOOM, min(MAX_ZOOM, float(zoom)))


def sheet_offset(size, avail, scroll):
    """Where the sheet starts on one axis: centred while it fits."""
    return max(0.0, (avail - size) / 2.0) - scroll


def clamp_scroll(scroll, size, avail):
    return max(0.0, min(scroll, max(0.0, size - avail)))


def anchored_scroll(old_size, new_size, avail, scroll, point):
    """The scroll that keeps the content under `point` there across a zoom."""
    frac = ((point - sheet_offset(old_size, avail, scroll)) / old_size
            if old_size > 0 else 0.5)
    wanted = max(0.0, (avail - new_size) / 2.0) + frac * new_size - point
    return clamp_scroll(wanted, new_size, avail)


def wheel_step(avail):
    return max(50.0, avail * 0.18)


def sync_document_track(bar, page, pages, view_h, max_sy, scroll_y):
    """Make one vertical bar cover the whole document, and return the height it
    gives each page.

    One screen per page when the sheet fits, so dragging the thumb turns pages.
    A sheet taller than the window adds that extra height, and the same thumb
    pans inside the page. The thumb is left alone while the user is holding it
    — writing the value back there pulls it out from under the pointer.
    """
    view_h = max(1, int(view_h))
    max_sy = max(0.0, max_sy)
    slot = view_h + int(max_sy)
    maximum = max(0, (pages - 1) * slot + int(max_sy))
    value = int(round(page * slot + scroll_y))
    # Qt stores scrollbar positions as signed 32-bit integers. A long
    # document at deep zoom can exceed that even though each page fits. Scale
    # the track only when necessary; keep page geometry in full pixel units.
    factor = max(1, (maximum + _QT_INT_MAX - 1) // _QT_INT_MAX)
    old_factor = getattr(bar, "_document_track_factor", 1)
    bar._document_track_factor = factor
    bar_maximum = (maximum + factor - 1) // factor
    # A drag lands anywhere inside a fitted page's slot. Snapping the thumb to
    # the top of that slot is what made it jump off the cursor.
    shown, offset = document_track_position(bar, bar.value(), slot, pages, view_h)
    matches = old_factor == factor and shown == page and abs(offset - scroll_y) < factor
    blocked = bar.blockSignals(True)
    bar.setRange(0, bar_maximum)
    if max_sy <= 1:
        bar.setSingleStep(max(1, slot // factor))
        bar.setPageStep(max(1, slot // factor))
    else:
        bar.setSingleStep(max(1, max(16, int(view_h * 0.08)) // factor))
        bar.setPageStep(max(1, int(view_h * 0.9) // factor))
    if not bar.isSliderDown() and not matches:
        # Round up: rounding down at the top of a page could map the thumb
        # back onto the previous page when a slot is not divisible by factor.
        bar.setValue(max(0, min((value + factor - 1) // factor, bar_maximum)))
    bar.blockSignals(blocked)
    return slot


def document_position(value, slot, pages, view_h):
    """(page, scroll within it) for a value of the document track."""
    page = min(max(0, pages - 1), max(0, int(value) // slot))
    return page, min(float(int(value) - page * slot), float(max(0, slot - view_h)))


def document_track_position(bar, value, slot, pages, view_h):
    """Decode a scrollbar value using the scale set by sync_document_track."""
    return document_position(value * getattr(bar, "_document_track_factor", 1),
                             slot, pages, view_h)


class ScreenWatcher:
    """Calls `changed` when a widget's monitor or that monitor's DPI changes,
    which a true-size view has to be recalculated for."""

    def __init__(self, widget, changed):
        self._widget = widget
        self._changed = changed
        self._window = None
        self._screen = None

    def _moved(self, _value):
        self.watch()
        self._changed()

    def watch(self):
        win = self._widget.window().windowHandle()
        if win is not self._window:
            self._disconnect(self._window, "screenChanged")
            self._window = win
            if win is not None:
                win.screenChanged.connect(self._moved)
        screen = win.screen() if win and win.screen() else QApplication.primaryScreen()
        if screen is not self._screen:
            self._disconnect(self._screen, "physicalDotsPerInchChanged")
            self._screen = screen
            if screen is not None:
                screen.physicalDotsPerInchChanged.connect(self._moved)

    def unwatch(self):
        self._disconnect(self._window, "screenChanged")
        self._disconnect(self._screen, "physicalDotsPerInchChanged")
        self._window = self._screen = None

    def _disconnect(self, sender, signal):
        if sender is None:
            return
        try:
            getattr(sender, signal).disconnect(self._moved)
        except (TypeError, RuntimeError):
            pass      # the window may be gone on tab close, or the monitor unplugged
