"""Printing: bitmap behavior."""
from tests.support import _app, _dispose
from tests.printing_support import _print_dialog


def test_print_as_bitmap_offers_a_resolution_and_only_then():
    """The rasterised route needs a resolution, and the number means nothing
    while the box is unticked — so it follows the tick, the way the duplex
    binding-edge selector follows its own checkbox."""
    tab, dlg = _print_dialog()
    try:
        assert not dlg.bitmap_check.isChecked(), "bitmap must not be the default"
        assert not dlg.bitmap_dpi.isEnabled(), \
            "the resolution is selectable while it does nothing"
        assert [dlg.bitmap_dpi.itemData(i) for i in range(dlg.bitmap_dpi.count())] \
            == [150, 300, 600, 1200]
        assert dlg.bitmap_dpi.currentData() == 300, "300 dpi is the sane default"

        dlg.bitmap_check.setChecked(True); _app.processEvents()
        assert dlg.bitmap_dpi.isEnabled()
    finally:
        _dispose(dlg, tab)
    return "150/300/600/1200 dpi, default 300, enabled only when ticked"


def test_the_chosen_dpi_is_what_gets_rasterised():
    """Unticked, the printer's own resolution is the right one to render at.
    Ticked, the operator has named one and it is theirs that must be used —
    asking for 150 dpi and getting the printer's 600 would be the setting
    quietly doing nothing."""
    tab, dlg = _print_dialog()
    try:
        assert dlg._raster_dpi(600) == 600, \
            "unticked, the printer's resolution should be left alone"
        dlg.bitmap_check.setChecked(True)
        for i, want in ((0, 150), (2, 600), (3, 1200)):
            dlg.bitmap_dpi.setCurrentIndex(i)
            assert dlg._raster_dpi(600) == want, \
                f"asked for {want} dpi, would rasterise at {dlg._raster_dpi(600)}"
    finally:
        _dispose(dlg, tab)
    return "the chosen dpi wins over the printer's, and only when chosen"
