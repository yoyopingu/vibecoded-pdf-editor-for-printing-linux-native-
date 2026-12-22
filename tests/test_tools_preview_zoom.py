"""Layout's preview zooms, pans and sharpens the way the page view does."""
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent

from tests.support import _app, _open, _spin, _wait_for, FX
from tools.panels.crop_resize import CropResizePanel
from tools.render.images import MAX_RENDER_PX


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
        assert pane._vbar.isVisibleTo(pane) and pane._hbar.isVisibleTo(pane)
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
        assert not pane._vbar.isVisibleTo(pane) and not pane._details
    finally:
        panel.close()
        panel.deleteLater()
        _app.processEvents()
