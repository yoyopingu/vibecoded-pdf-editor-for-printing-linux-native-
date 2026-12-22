"""
Zoom and scroll rules shared by the page view and the output-sheet previews.

One copy, so Ctrl+wheel keeps the same point under the pointer and "100%" means
the same size on screen in the Preview and in Layout.
"""
from PyQt6.QtWidgets import QApplication


MIN_ZOOM = 0.1
MAX_ZOOM = 40.0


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
